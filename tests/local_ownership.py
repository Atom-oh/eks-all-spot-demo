#!/usr/bin/env python3
"""Local check (fake nodes, real kro + Argo Rollouts): does every field keep exactly one writer through a canary?
usage: KUBECONFIG=... local_ownership.py measurements/local/ownership.json"""
import json, subprocess, sys, time, collections
NS = "own"; OUT = {}
def k(*a, inp=None, check=True):
    r = subprocess.run(["kubectl", *a], input=inp, capture_output=True, text=True)
    if check and r.returncode: raise SystemExit(f"{a}: {r.stderr[:600]}")
    return r.stdout
get = lambda *a: json.loads(k("get", *a, "-n", NS, "-o", "json"))
apply = lambda o: k("apply", "-n", NS, "-f", "-", inp=o if isinstance(o, str) else json.dumps(o))
def rec(n, v): OUT[n] = v; print(n, json.dumps(v), flush=True)
def wait(fn, t=60):
    s = time.time()
    while time.time() - s < t:
        if fn(): return round(time.time() - s, 1)
        time.sleep(0.3)
def job(ok): return {"apiVersion": "batch/v1", "kind": "Job", "spec": {"backoffLimit": 0, "template": {"metadata": {} if ok else {"annotations": {"fail": "1"}}, "spec": {"restartPolicy": "Never", "nodeSelector": {} if ok else {"nowhere": "1"}, "containers": [{"name": "x", "image": "x"}]}}, **({} if ok else {"activeDeadlineSeconds": 1})}}
def template(name, ok=True): apply({"apiVersion": "argoproj.io/v1alpha1", "kind": "AnalysisTemplate", "metadata": {"name": name}, "spec": {"args": [{"name": "version", "value": ""}], "metrics": [{"name": "j", "provider": {"job": {"spec": job(ok)["spec"]}}}]}})
weights = lambda: tuple(r["weight"] for r in get("virtualservice", "web")["spec"]["http"][0]["route"])
ro = lambda: get("rollout", "web-base").get("status", {})
zone = {n["metadata"]["name"]: n["metadata"]["labels"]["topology.kubernetes.io/zone"][-1] for n in json.loads(k("get", "nodes", "-o", "json"))["items"]}
def ready(sel):
    c = collections.Counter({z: 0 for z in "abc"})
    for p in get("pods", "-l", f"app=web,{sel}")["items"]:
        if not p["metadata"].get("deletionTimestamp") and any(q["type"] == "Ready" and q["status"] == "True" for q in p.get("status", {}).get("conditions", [])): c[zone[p["spec"]["nodeName"]]] += 1
    return dict(c)
def follow(secs, on=None):
    seen, low, full, end = [], {z: 99 for z in "abc"}, [], time.time() + secs
    while time.time() < end:
        w, r, st = weights(), ro(), ready("track=stable"); cur = [list(w), r.get("phase"), r.get("currentStepIndex")]
        if not seen or seen[-1] != cur: seen.append(cur)
        low = {z: min(low[z], st[z]) for z in low}
        if w[1] == 100: full.append([round(time.time(), 1), ready(f"version={get('webapp', 'web')['spec']['version']}")])
        if on: on(cur)
        if len(seen) > 1 and (r.get("phase") == "Healthy" and w == (100, 0) or r.get("abort") and w == (100, 0)): break
        time.sleep(0.2)
    return {"weights_phase_step": seen, "min_ready_stable_per_zone": low, "ready_in_canary_subset_while_weight_100": full}

k("delete", "ns", NS, "--ignore-not-found", "--timeout=60s"); k("create", "ns", NS)
for n, z in zone.items(): k("label", "node", n, f"zonal.lab/pool={'base' if n.endswith('1') else 'surge'}", "--overwrite")
template("web-canary"); template("web-promote-spot"); apply(open("kro/routing.yaml").read())
k("create", "sa", "web", "-n", NS)
inst = {"apiVersion": "demo.lab/v1alpha1", "kind": "WebApp", "metadata": {"name": "web"}, "spec": {"image": "web", "version": "v1", "zones": {z: f"zone-{z}" for z in "abc"}, "spotVersions": {z: "v1" for z in "abc"}}}
apply(inst)
rec("deploy_healthy_s", wait(lambda: "web-base" in k("get", "rollout", "-n", NS, "-o", "name") and ro().get("phase") == "Healthy" and sum(ready("track=stable").values()) == 9))
rec("ready_stable", ready("track=stable"))
rec("scaledobject_a", {q: v for q, v in get("scaledobject", "web-spot-a")["spec"].items() if "Replica" in q or q == "triggers"})
# stand-in for the HPA: another writer sets replicas; zone c gets no Spot Pod at all
for z, n in ("a", 4), ("b", 3), ("c", 0): k("scale", "deploy", f"web-spot-{z}", "-n", NS, f"--replicas={n}")
time.sleep(12)
rec("hpa_owned_replicas_kept", {z: get("deploy", f"web-spot-{z}")["spec"]["replicas"] for z in "abc"})
# plan B writes boost; the human spec stays as it is
k("patch", "webapp", "web", "-n", NS, "--type=merge", "-p", '{"spec":{"boost":{"b":3}}}', "--field-manager=boost"); time.sleep(4)
rec("boost_b3_min", {z: get("scaledobject", f"web-spot-{z}")["spec"]["minReplicaCount"] for z in "abc"})
k("patch", "webapp", "web", "-n", NS, "--type=merge", "-p", '{"spec":{"boost":{"b":0}}}', "--field-manager=boost")

done = []
def promote(cur):
    if cur[2] == 6 and not done: done.append(1); k("patch", "webapp", "web", "-n", NS, "--type=merge", "-p", '{"spec":{"spotVersions":{"a":"v2","b":"v2","c":"v2"}}}', "--field-manager=promoter")
k("patch", "webapp", "web", "-n", NS, "--type=merge", "-p", '{"spec":{"version":"v2"}}')
rec("good_canary", follow(150, promote)); time.sleep(3)
img = lambda: {d["metadata"]["name"]: d["spec"]["template"]["spec"]["containers"][0]["image"] for d in get("deploy")["items"]}
rec("after_good", {"spot": img(), "replicas": {z: get("deploy", f"web-spot-{z}")["spec"]["replicas"] for z in "abc"}, "real_dr_subsets": get("destinationrule", "web")["spec"]["subsets"], "decoy_subsets": get("destinationrule", "web-rollouts-hashes")["spec"]["subsets"]})
k("delete", "analysistemplate", "web-canary", "-n", NS); template("web-canary", ok=False)
k("patch", "webapp", "web", "-n", NS, "--type=merge", "-p", '{"spec":{"version":"v3"}}')
rec("bad_canary", follow(150)); time.sleep(3); rec("after_bad", {"spot": img(), "weights": weights(), "stable": ready("track=stable")})

# counter-test: the VirtualService inside a kro bundle, a second writer moves the weights
vs = get("virtualservice", "web")["spec"]
apply({"apiVersion": "kro.run/v1alpha1", "kind": "ResourceGraphDefinition", "metadata": {"name": "vsinkro"}, "spec": {"schema": {"apiVersion": "v1alpha1", "kind": "VsInKro", "group": "demo.lab", "spec": {"x": "string | default=\"\""}}, "resources": [{"id": "vs", "template": {"apiVersion": "networking.istio.io/v1", "kind": "VirtualService", "metadata": {"name": "owned"}, "spec": {**vs, "hosts": ["owned"]}}}]}})
wait(lambda: json.loads(k("get", "rgd", "vsinkro", "-o", "json")).get("status", {}).get("state") == "Active"); apply({"apiVersion": "demo.lab/v1alpha1", "kind": "VsInKro", "metadata": {"name": "t"}, "spec": {}})
wait(lambda: "owned" in k("get", "virtualservice", "-n", NS, "-o", "name")); time.sleep(2)
k("patch", "virtualservice", "owned", "-n", NS, "--type=json", "-p", '[{"op":"replace","path":"/spec/http/0/route/0/weight","value":80},{"op":"replace","path":"/spec/http/0/route/1/weight","value":20}]')
t = wait(lambda: get("virtualservice", "owned")["spec"]["http"][0]["route"][0]["weight"] == 100, 30); rec("vs_in_kro_reverted", {"after_s": t, "generation": get("virtualservice", "owned")["metadata"]["generation"]})  # 1 create, 2 foreign write, 3 kro
k("delete", "vsinkro", "t", "-n", NS); k("delete", "rgd", "vsinkro")
json.dump(OUT, open(sys.argv[1], "w"), indent=1)
