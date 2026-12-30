"""HTTP probes for the real read-only case service during Kubernetes changes."""
import argparse
from collections import Counter
import hashlib
import json
from pathlib import Path
import time
from urllib.error import HTTPError
from urllib.request import Request, urlopen


def read_json(url):
    request=Request(url,headers={"Connection":"close"})
    with urlopen(request,timeout=5) as response:
        return json.load(response),dict(response.headers.items())


def fingerprint(value):
    return hashlib.sha256(json.dumps(value,sort_keys=True,separators=(",",":"),ensure_ascii=False).encode()).hexdigest()


def read_case(url,case_id):
    doc,headers=read_json(url.rstrip("/")+"/cases/"+case_id)
    if doc.get("case_id")!=case_id or doc.get("human_review") is not True:
        raise AssertionError("Wrong case or review status")
    headers={key.lower():value for key,value in headers.items()}
    release=headers.get("x-banking-release")
    instance=headers.get("x-banking-instance")
    if not release or not instance:
        raise AssertionError("Missing image release or pod identity header")
    return release,instance,fingerprint(doc)


def route_probe(url,case_id,release,pods,expected=None,max_samples=90):
    expected_pods=set(pods)
    if len(expected_pods)!=3:
        raise AssertionError("Expected three distinct ready pods")
    observed=Counter()
    for _ in range(max_samples):
        actual_release,instance,digest=read_case(url,case_id)
        if expected is None:
            expected=digest
        if actual_release!=release or instance not in expected_pods or digest!=expected:
            raise AssertionError("Unexpected release, unready/unknown pod or changed case through Service")
        observed[instance]+=1
        if set(observed)==expected_pods:
            return {"release":release,"pods":sorted(observed),"samples":sum(observed.values()),
                    "per_pod":dict(observed),"case_fingerprint":expected}
        time.sleep(.12)
    raise AssertionError("Service did not route to every ready replica")


def monitor(url,case_id,expected,ready_path,stop_path):
    ready=Path(ready_path)
    stop=Path(stop_path)
    releases=Counter()
    instances=Counter()
    errors=[]
    samples=error_count=0
    started=time.monotonic()
    while not stop.exists():
        samples+=1
        try:
            release,instance,digest=read_case(url,case_id)
            if digest!=expected:
                raise AssertionError("Persisted case changed during Kubernetes transition")
            releases[release]+=1
            instances[instance]+=1
            if not ready.exists():
                ready.touch()
        except Exception as e:
            error_count+=1
            if len(errors)<10:
                errors.append(f"{type(e).__name__}: {str(e)[:160]}")
        time.sleep(.25)
    result={"samples":samples,"errors":error_count,"error_examples":errors,
            "success_by_release":dict(releases),"success_by_pod":dict(instances),
            "duration_seconds":round(time.monotonic()-started,2),"case_fingerprint":expected}
    return result


def direct_blocked(url,expected_pod,expected_release):
    doc,headers=read_json(url.rstrip("/")+"/live")
    headers={key.lower():value for key,value in headers.items()}
    if doc!={"status":"alive"} or headers.get("x-banking-instance")!=expected_pod or headers.get("x-banking-release")!=expected_release:
        raise AssertionError("Blocked pod did not expose expected process identity")
    try:
        read_json(url.rstrip("/")+"/not-ready-m5-drill")
    except HTTPError as exc:
        if exc.code!=404:
            raise
    else:
        raise AssertionError("Intentionally bad readiness path unexpectedly succeeds")
    return {"pod":expected_pod,"release":expected_release,"liveness":200,"readiness_path":404}


def main():
    p=argparse.ArgumentParser()
    subs=p.add_subparsers(dest="mode",required=True)
    a=subs.add_parser("probe")
    for arg in ("url","case_id","release","pods"): a.add_argument(arg)
    a.add_argument("--fingerprint")
    a=subs.add_parser("monitor")
    for arg in ("url","case_id","fingerprint","ready_path","stop_path"): a.add_argument(arg)
    a=subs.add_parser("blocked")
    for arg in ("url","pod","release"): a.add_argument(arg)
    args=p.parse_args()
    if args.mode=="probe":
        result=route_probe(args.url,args.case_id,args.release,args.pods.split(","),args.fingerprint)
    elif args.mode=="blocked":
        result=direct_blocked(args.url,args.pod,args.release)
    else:
        result=monitor(args.url,args.case_id,args.fingerprint,args.ready_path,args.stop_path)
    print(json.dumps(result,sort_keys=True),flush=True)
    if args.mode=="monitor" and (result["errors"] or result["samples"]==0):
        raise SystemExit(1)


if __name__=="__main__":
    main()
