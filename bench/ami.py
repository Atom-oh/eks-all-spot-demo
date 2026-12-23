#!/usr/bin/env python3
"""How long a new node takes from NodeClaim to the first ready application Pod, AL2023 against Bottlerocket (CRITERIA.md section 12).
usage: ami.py run | report        run needs platform/ami-test.yaml applied; the zones run side by side, inside a zone the AMIs alternate."""
import datetime as dt, json, os, re, statistics as st, subprocess, sys, time
from concurrent.futures import ThreadPoolExecutor
OUT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "measurements", "ami", "nodes.json")
NS, AMIS, TYPES = "fare", ("al2023", "bottlerocket"), ("c9g.large", "c8g.large")
PAIRS = [(TYPES[i // 2], AMIS if i % 2 == 0 else AMIS[::-1]) for i in range(4)]   # per zone: each type twice, each AMI first twice
STEPS = ("launched", "registered", "node_ready", "pod_ready")

def k(*a, data=None): return subprocess.run(["kubectl", *a], input=data, capture_output=True, text=True, check=True).stdout
def get(*a): return json.loads(k("get", *a, "-o", "json"))
def ts(s): return dt.datetime.fromisoformat(s.replace("Z", "+00:00")).timestamp()
def cond(o, t): return next((ts(c["lastTransitionTime"]) for c in o["status"].get("conditions", []) if c["type"] == t and c["status"] == "True"), None)
def seconds(s): return round(sum(float(n) * {"ms": .001, "s": 1, "m": 60}[u] for n, u in re.findall(r"([\d.]+)(ms|s|m)", s)), 3)

def pod(name, ami, zone, itype):
    """The Pod of the query service as it is deployed, on a pool of its own and without traffic: no Service selects the new labels."""
    t = get("deploy", "query-" + zone[-1], "-n", NS)["spec"]["template"]; s = t["spec"]
    s.pop("topologySpreadConstraints", None); s.pop("affinity", None)
    s["nodeSelector"] = {"zonal.lab/pool": "ami-" + ami, "topology.kubernetes.io/zone": zone, "node.kubernetes.io/instance-type": itype}
    s["tolerations"] = [{"key": "zonal.lab/ami", "operator": "Exists"}]; s["terminationGracePeriodSeconds"] = 5
    for c in s["containers"]: c.pop("lifecycle", None)
    return {"apiVersion": "v1", "kind": "Pod", "metadata": {"name": name, "namespace": NS, "labels": {"app": "ami-test", "role": "main"}, "annotations": t["metadata"].get("annotations", {})}, "spec": s}

def pulls(names):
    r = {}
    for ns in (NS, "kube-system", "amazon-guardduty"):
        for e in get("events", "-n", ns, "--field-selector", "reason=Pulled")["items"]:
            m = re.search(r'pulled image "[^"]*/([^/"]+)" in (\S+) \((\S+) including waiting\)', e["message"])
            if m and e["involvedObject"]["name"] in names: r[m[1]] = {"pull_s": seconds(m[2]), "with_waiting_s": seconds(m[3])}
    return r

def one(ami, zone, itype, n):
    name = f"ami-{ami}-{zone[-1]}-{n}"; t0 = time.time(); k("apply", "-f", "-", data=json.dumps(pod(name, ami, zone, itype))); claim = None
    try:
        while True:
            p = get("pod", name, "-n", NS)
            if cond(p, "Ready"): break
            if time.time() - t0 > 420: raise RuntimeError(f"{name} not ready: {json.dumps(p['status'].get('conditions'))[:600]}")
            time.sleep(2)
        node = get("node", p["spec"]["nodeName"]); claim = next(c for c in get("nodeclaims")["items"] if c["status"].get("nodeName") == p["spec"]["nodeName"])
        c0 = ts(claim["metadata"]["creationTimestamp"])
        if c0 < int(t0): raise RuntimeError(f"{name} landed on an older node")
        while True:   # the agents of the node must come up as well
            ds = [x for x in get("pods", "-A", "--field-selector", "spec.nodeName=" + p["spec"]["nodeName"])["items"] if x["metadata"]["name"] != name]
            if len(ds) >= 4 and all(cond(x, "Ready") for x in ds): break
            if time.time() - t0 > 480: raise RuntimeError(f"agents not ready on the node of {name}: {[x['metadata']['name'] for x in ds if not cond(x, 'Ready')]}")
            time.sleep(2)
        every = [p, *ds]; at = {"launched": cond(claim, "Launched"), "registered": ts(node["metadata"]["creationTimestamp"]), "node_ready": cond(node, "Ready"), "pod_ready": cond(p, "Ready")}
        r = {"ami": ami, "zone": zone[-1], "type": itype, "pair": n, "os": node["status"]["nodeInfo"]["osImage"], "capacity": node["metadata"]["labels"]["karpenter.sh/capacity-type"],
             **{s: at[s] - c0 for s in STEPS}, "pod_scheduled": cond(p, "PodScheduled") - c0, "agents_ready": max(cond(x, "Ready") for x in ds) - c0,
             "restarts": sum(c["restartCount"] for x in every for c in x["status"].get("containerStatuses", []) + x["status"].get("initContainerStatuses", [])),
             "pulls": pulls({x["metadata"]["name"] for x in every})}
        print(name, itype, {s: r[s] for s in STEPS}, flush=True); return r
    finally:
        k("delete", "pod", name, "-n", NS, "--wait=false", "--ignore-not-found")
        if claim: k("delete", "nodeclaim", claim["metadata"]["name"], "--wait=false", "--ignore-not-found")

def zone_runs(zone): return [one(a, zone, t, n) for n, (t, order) in enumerate(PAIRS, 1) for a in order]
def decide(rows, need=10):
    m = {a: [r["pod_ready"] for r in rows if r["ami"] == a] for a in AMIS}
    if any(len(v) < need for v in m.values()): return None
    return "bottlerocket" if st.median(m["bottlerocket"]) <= st.median(m["al2023"]) else "al2023"
def report(rows):
    print("| AMI | nodes | " + " | ".join(f"{s}, median (min-max) s" for s in STEPS) + " | restarts |\n|" + "---|" * (len(STEPS) + 3))
    for a in AMIS:
        v = [r for r in rows if r["ami"] == a]
        print(f"| {a} | {len(v)} | " + " | ".join(f"{st.median(x):.1f} ({min(x):.0f}-{max(x):.0f})" for s in STEPS if (x := [r[s] for r in v])) + f" | {sum(r['restarts'] for r in v)} |")
    print("\n| image, first pull | " + " | ".join(f"{a}, median s" for a in AMIS) + " |\n|---|---|---|")
    for i in sorted({i for r in rows for i in r["pulls"]}):
        x = [[r["pulls"][i]["with_waiting_s"] for r in rows if r["ami"] == a and i in r["pulls"]] for a in AMIS]
        print(f"| {i} | " + " | ".join(f"{st.median(v):.1f} (n={len(v)})" if v else "-" for v in x) + " |")
    P = {}; [P.setdefault((r["zone"], r["pair"]), {}).update({r["ami"]: r["pod_ready"]}) for r in rows]; d = [p["bottlerocket"] - p["al2023"] for p in P.values() if len(p) == 2]
    print(f"\npairs in which Bottlerocket was faster: {sum(x < 0 for x in d)} of {len(d)}, median difference {st.median(d):+.1f} s\ndecision on the time alone: {decide(rows)}")

if __name__ == "__main__":
    if sys.argv[1] == "run":
        zones = [os.environ["ZONE_" + z] for z in "ABC"]
        with ThreadPoolExecutor(3) as ex: rows = [r for v in ex.map(zone_runs, zones) for r in v]
        os.makedirs(os.path.dirname(OUT), exist_ok=True); json.dump(rows, open(OUT, "w"), indent=1)
    report(json.load(open(OUT)))
