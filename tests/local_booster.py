#!/usr/bin/env python3
"""Local check of plan B (fake nodes, real kro): events in, WebApp.spec.boost and minReplicaCount out.
usage: KUBECONFIG=... local_booster.py <app binary> measurements/local/booster.json   (needs the kro bundle, KEDA and NodeClaim CRDs)"""
import json, os, subprocess, sys, time
NS, OUT = "web", {}
def k(*a, inp=None, check=True):
    r = subprocess.run(["kubectl", *a], input=inp, capture_output=True, text=True)
    if check and r.returncode: raise SystemExit(f"{a}: {r.stderr[:500]}")
    return r.stdout
apply = lambda o: k("apply", "-f", "-", inp=json.dumps(o)); get = lambda *a: json.loads(k("get", *a, "-o", "json"))
def rec(n, v): OUT[n] = v; print(n, json.dumps(v), flush=True)
mins = lambda: {z: get("scaledobject", f"web-spot-{z}", "-n", NS)["spec"]["minReplicaCount"] for z in "abc"}
def until(want, t=30):
    s = time.time()
    while time.time() - s < t:
        if mins() == want: return round(time.time() - s, 1)
        time.sleep(0.2)
    return f"TIMEOUT {mins()}"
nodes = {n["metadata"]["name"]: n["metadata"]["labels"]["topology.kubernetes.io/zone"][-1] for n in get("nodes")["items"]}
def ready(zone, status):
    for n, z in nodes.items():
        if z == zone:
            c = [x for x in get("node", n)["status"]["conditions"] if x["type"] != "Ready"] + [{"type": "Ready", "status": status, "reason": "test", "message": "", "lastHeartbeatTime": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), "lastTransitionTime": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())}]
            k("patch", "node", n, "--subresource=status", "--type=merge", "-p", json.dumps({"status": {"conditions": c}}))
def claim(name, node, reason=None):
    apply({"apiVersion": "karpenter.sh/v1", "kind": "NodeClaim", "metadata": {"name": name, "finalizers": ["demo.lab/hold"]}, "spec": {"nodeClassRef": {"group": "x.y", "kind": "X", "name": "x"}, "requirements": [{"key": "a.b/c", "operator": "Exists"}]}})
    c = [{"type": "DisruptionReason", "status": "True", "reason": reason, "message": "", "lastTransitionTime": "2026-01-01T00:00:00Z"}] if reason else []
    k("patch", "nodeclaim", name, "--subresource=status", "--type=merge", "-p", json.dumps({"status": {"nodeName": node, "conditions": c}})); k("delete", "nodeclaim", name, "--wait=false")
def release(name): k("patch", "nodeclaim", name, "--type=merge", "-p", '{"metadata":{"finalizers":null}}', check=False)

[release(c["metadata"]["name"]) for c in get("nodeclaims")["items"]]; k("delete", "nodeclaim", "--all", "--timeout=20s")   # leftovers of an aborted run
for z in "abc": ready(z, "True")
k("delete", "ns", NS, "--ignore-not-found", "--timeout=60s"); k("create", "ns", NS); k("create", "sa", "web", "-n", NS)
for n in nodes: k("label", "node", n, f"zonal.lab/pool={'base' if n.endswith('1') else 'surge'}", "--overwrite")
for t in ("web-canary", "web-promote-spot"): apply({"apiVersion": "argoproj.io/v1alpha1", "kind": "AnalysisTemplate", "metadata": {"name": t, "namespace": NS}, "spec": {"args": [{"name": "version", "value": ""}], "metrics": [{"name": "j", "provider": {"job": {"spec": {"template": {"spec": {"restartPolicy": "Never", "containers": [{"name": "x", "image": "x"}]}}}}}}]}})
k("apply", "-n", NS, "-f", "kro/routing.yaml"); apply({"apiVersion": "demo.lab/v1alpha1", "kind": "WebApp", "metadata": {"name": "web", "namespace": NS}, "spec": {"image": "web", "version": "v1", "zones": {z: f"zone-{z}" for z in "abc"}}})
time.sleep(5); [k("scale", "deploy", f"web-spot-{z}", "-n", NS, "--replicas=2") for z in "abc"]; time.sleep(3)
start = lambda i: subprocess.Popen([sys.argv[1], "booster"], env={**os.environ, "OPS_LISTEN": f"127.0.0.1:1922{i}", "POD": f"p{i}", "RESTORE_AFTER": "10s", "LEASE_STALE": "120s"}, stdout=open(f"{os.environ['WORK']}/booster-{i}.log", "w"), stderr=subprocess.STDOUT)
p = [start(1)]; time.sleep(3); p.append(start(2)); time.sleep(3)
try:
    rec("idle", mins())
    kwok = int(subprocess.run(["pgrep", "-f", "kwok-controller .*spotzone-kwok"], capture_output=True, text=True).stdout.split()[0]); os.kill(kwok, 19)   # else it repairs its fake nodes at once
    ready("a", "Unknown"); rec("zone a dark: b and c go to 2 + ceil(4/2) = 4, after s", until({"a": 1, "b": 4, "c": 4}))
    p[0].kill(); time.sleep(12); rec("leader killed: boost survives", mins()); os.kill(kwok, 18)
    ready("a", "True"); rec("zone a back: restored after s (hold 10 s)", until({"a": 1, "b": 1, "c": 1}, 40))
    node = get("pods", "-n", NS, "-l", "spot-zone=b")["items"][0]["spec"]["nodeName"]
    claim("c-consolidation", node, "Underutilized"); time.sleep(4); rec("consolidation is ignored", mins()); release("c-consolidation"); time.sleep(1)
    n = sum(x["spec"]["nodeName"] == node for x in get("pods", "-n", NS, "-l", "spot-zone=b")["items"])
    claim("c-spot", node); rec(f"Spot reclaim in b with {n} Pods on the node: only b grows, after s", until({"a": 1, "b": 2 + n, "c": 1})); release("c-spot")
    rec("restored after s", until({"a": 1, "b": 1, "c": 1}, 40))
    m = get("webapp", "web", "-n", NS, "--show-managed-fields")["metadata"]["managedFields"]
    rec("writer of spec.boost", [f["manager"] for f in m if "f:boost" in f.get("fieldsV1", {}).get("f:spec", {})])
finally: [x.kill() for x in p]; k("delete", "ns", NS, "--wait=false")
json.dump(OUT, open(sys.argv[2], "w"), indent=1)
