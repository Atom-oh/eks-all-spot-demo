#!/usr/bin/env python3
"""One rollout, watched from outside.
usage: run.py N|O CASE NUMBER | all
cases: deploy good canary-bad late-bad kill replace lose reclaim (needs cluster-reclaim.yaml)      (O, the design of part 1's repository: kill replace)"""
import json, os, re, subprocess, sys, threading, time
HERE = os.path.dirname(os.path.abspath(__file__)); os.chdir(HERE)
os.environ["KUBECONFIG"] = f"{HERE}/.work/kubeconfig"
CP, NS, OUT, SOAK, RATE = "kro-app-control-plane", "fare", os.environ.get("OUT", "../results/kind"), 15, {"query": 400, "book": 150}
PLAN = [("N", "deploy"), ("N", "good"), ("N", "canary-bad"), ("N", "late-bad"), ("N", "kill"), ("O", "kill"), ("N", "replace"), ("O", "replace"), ("N", "lose")]
NEW = {"canary-bad": "v3-bad", "late-bad": "v4-late"}

def sh(*a, inp=None, check=True):
    r = subprocess.run(a, input=inp, capture_output=True, text=True)
    if check and r.returncode: raise RuntimeError(f"{' '.join(a)[:200]}: {r.stderr[:500]}")
    return r.stdout
k = lambda *a, **o: sh("kubectl", "-n", NS, *a, **o)
def get(*a): s = k("get", *a, "-o", "json", "--ignore-not-found"); return json.loads(s) if s.strip() else None
def items(*a): return (get(*a) or {}).get("items", [])
def wait(f, limit, what, every=0.3):
    end = time.time() + limit
    while time.time() < end:
        if (x := f()): return x
        time.sleep(every)
    raise RuntimeError(f"gave up waiting for: {what}")
class Watch(threading.Thread):
    def __init__(s, *a):
        super().__init__(daemon=True); s.log = []; s.p = subprocess.Popen(["kubectl", "-n", NS, "get", *a, "-w", "--output-watch-events", "-o", "json"], stdout=subprocess.PIPE, text=True); s.start()
    def run(s):
        d, buf = json.JSONDecoder(), ""
        while (c := os.read(s.p.stdout.fileno(), 1 << 16)):
            buf += c.decode(errors="replace")
            while buf.strip():
                try: o, n = d.raw_decode(buf.lstrip())
                except ValueError: break
                buf = buf.lstrip()[n:]; s.log.append((time.time(), o["type"], o["object"]))
    def stop(s): s.p.terminate()
ok = lambda p: any(c["type"] == "Ready" and c["status"] == "True" for c in p.get("status", {}).get("conditions", []))
lab = lambda p: p["metadata"]["labels"]
def alive(): return [p for p in items("pods", "-l", "app=fare") if not p["metadata"].get("deletionTimestamp")]
def runs(version): ps = alive(); return len(ps) >= 17 and all(ok(p) and lab(p)["version"] == version for p in ps) and len({(lab(p)["svc"], lab(p).get("zone-key")) for p in ps}) == 8

ZONES = [{"key": z, "name": f"kind-{z}"} for z in "abc"]
def app(design, version):
    if design == "N":
        y = open("../app.yaml").read()
        for a, b in {"APP_TAG": version, "IMAGE": "spot-app", "TABLE": "", "MESH": "false", "SOAK": str(SOAK), **{f"ZONE_{z.upper()}": f"kind-{z}" for z in "abc"}}.items(): y = y.replace("${%s}" % a, b)
        return y
    return json.dumps({"apiVersion": "demo.lab/v1alpha1", "kind": "FareApp", "metadata": {"name": "fare", "namespace": NS}, "spec": {"version": version, "image": "spot-app", "table": "", "zones": ZONES, "services": [{"name": "query", "min": 3, "max": 40}, {"name": "book", "min": 2, "max": 8, "gateShare": "0.1"}]}})
KIND = {"N": "spotapp", "O": "fareapp"}

def clean():
    for x in KIND.values(): k("delete", x, "fare", "--ignore-not-found", "--timeout=60s", check=False)
    k("delete", "deploy", "guard", "--ignore-not-found"); k("delete", "service", *RATE, "--ignore-not-found"); k("delete", "analysisruns,jobs", "--all", "--ignore-not-found"); k("delete", "pods", "-l", "app=fare", "--grace-period=0", "--force", "--ignore-not-found")
    wait(lambda: not items("pods", "-l", "app=fare"), 60, "the old application to go")

def load(svc, path, body=None):
    p = next(p for p in items("pods", "-l", f"app=load-{svc}") if ok(p)); u = f"/api/v1/namespaces/{NS}/pods/{p['metadata']['name']}:9100/proxy{path}"
    return sh("kubectl", "create", "--raw", u, "-f", "-", inp=json.dumps(body)) if body is not None else json.loads(sh("kubectl", "get", "--raw", u))
def rate(on):
    for s, r in RATE.items(): load(s, "/plan", [{"at": time.time(), "rps": r if on else 0, "ramp": 0}])

def kill(label):
    pids = []
    for p in items("pods", "-l", label):
        for c in p["status"].get("containerStatuses", []):
            if "running" in c["state"]: pids.append(sh("docker", "exec", CP, "crictl", "inspect", "-o", "go-template", "--template", "{{.info.pid}}", c["containerID"].split("//")[1]).strip())
    assert pids, f"nothing to kill: {label}"; sh("docker", "exec", CP, "kill", "-9", *pids); return time.time(), len(pids)

APP = lambda: [n for n in items("nodes", "-l", "zonal.lab/pool=app")]
taken = []
def give_back(use=True):
    """Takes the mark away. The node stays closed until the next run (use=False)."""
    for n in APP(): sh("kubectl", "patch", "node", n["metadata"]["name"], "--type=merge", "-p", json.dumps({"metadata": {"annotations": {"zonal.lab/notice": None, "zonal.lab/counted": None}}} | ({"spec": {"unschedulable": None}} if use else {})))
def take():
    """What the controller of part 4 does when the notice of EC2 comes: mark and close the node. Here the fuller one of zone c."""
    at = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()); on = [p["spec"].get("nodeName") for p in alive()]; t = time.time()
    n = max((n["metadata"]["name"] for n in APP() if n["metadata"]["labels"]["topology.kubernetes.io/zone"] == "kind-c"), key=on.count)
    sh("kubectl", "patch", "node", n, "--type=merge", "-p", json.dumps({"metadata": {"annotations": {"zonal.lab/notice": at}}, "spec": {"unschedulable": True}})); taken[:] = [n]
    return t

def one(d, case, n):
    print(f"== {d} {case} {n}", flush=True); now = get(KIND[d], "fare")
    if case == "deploy" or not (now and runs("v1") and (d == "O" or now.get("status", {}).get("phase") == "Stable" and now["spec"]["version"] == "v1")): # start from a fresh v1
        clean(); w = Watch("pods", "-l", "app=fare"); t = time.time()
        if d == "O": sh("kubectl", "apply", "-f", ".work/old-support.yaml")
        k("apply", "-f", "-", inp=app(d, "v1")); wait(lambda: runs("v1"), 240, "17 ready Pods of v1")
        if d == "O": wait(lambda: len(get("fareapp", "fare")["spec"].get("rollout", {}).get("versions", {})) == 3 and not [p for p in alive() if lab(p)["role"] == "temp"], 60, "the guard to write the versions of the zones")
        if d == "N": wait(lambda: get("spotapp", "fare").get("status", {}).get("phase") == "Stable", 60, "phase Stable")
        took = round(time.time() - t, 1); w.stop()
        if case == "deploy":
            kinds = {}
            for r in ("zonerollouts.demo.lab", "reclaimpolicies.demo.lab", "deployments.apps", "scaledobjects.keda.sh", "horizontalpodautoscalers.autoscaling", "rollouts.argoproj.io", "analysistemplates.argoproj.io", "services", "poddisruptionbudgets.policy"):
                kinds[r] = len([x for x in items(r) if not re.match("load|zone-rollout|reclaim-policy", x["metadata"]["name"])])
            return save(d, case, n, {"seconds_to_ready": took, "applied": 1, "made": kinds, "pass": {"ready_in_180s": took <= 180}})
        time.sleep(12)   # the metrics of the first Pods
    elif d == "O": sh("kubectl", "apply", "-f", ".work/old-support.yaml")
    old, new = "v1", NEW.get(case, "v2"); rate(True); time.sleep(20 if case.endswith("bad") else 8)
    if case == "reclaim":
        k("delete", "pod", "-l", "app in (zone-rollout,reclaim-policy)"); time.sleep(12)   # fresh Pods: after several SIGKILLs the kubelet waits longer and longer
        give_back(); deps, pol = Watch("deploy", "-l", "app=fare"), Watch("reclaimpolicy", "fare")
    pods, cr = Watch("pods", "-l", "app=fare"), Watch(KIND[d], "fare"); time.sleep(2); t0 = time.time(); acted = done = None; hit = 0
    if case == "replace": k("replace", "-f", "-", inp=app(d, new))
    else: k("patch", KIND[d], "fare", "--type=merge", "-p", json.dumps({"spec": {"version": new}}))
    def in_b():
        return any(lab(p)["role"] == "main" and lab(p).get("zone-key") == "b" and lab(p)["version"] == new for _, _, p in list(pods.log))
    limit = t0 + (420 if d == "O" else 300); closed = None
    while time.time() < limit:
        if case == "reclaim" and acted and not closed and not any(p["spec"].get("nodeName") == taken[0] and lab(p)["role"] != "canary" for p in items("pods", "-l", "app=fare")):   # here EC2 would take the instance, with a canary that is still on it
            for p in items("pods", "-l", "app=fare,role=canary"):
                if p["spec"].get("nodeName") == taken[0]: k("delete", "pod", p["metadata"]["name"], "--grace-period=0", "--force")
            give_back(False); closed = time.time()
        if case in ("kill", "lose", "reclaim") and not acted and in_b():
            if case == "reclaim": acted = take(); time.sleep(6); _, hit = kill("app in (zone-rollout,reclaim-policy)")
            elif case == "lose": k("delete", "zonerollout", "fare", "--wait=false"); acted = time.time()
            else: acted, hit = kill("app=promoter" if d == "O" else "app=zone-rollout")
        s = (get(KIND[d], "fare") or {}).get("status", {})
        if d == "N" and (s.get("phase") == "Stable" and runs(new) or s.get("phase") == "RolledBack" and runs(old)): done = time.time(); break
        if d == "O" and case == "replace" and runs(new): done = time.time(); break
        if d == "O" and acted and time.time() - acted > 90: break     # nothing works on it any more: this is how it stays
        time.sleep(0.4)
    time.sleep(3); stop = time.time(); rate(False)
    if case.endswith("bad") or case in ("kill",): pass
    fail, sent, by = {}, {}, {}
    for s in RATE:
        secs = load(s, f"/result?from={int(t0)}&to={int(stop - 2.5)}")["seconds"]; sent[s] = sum(x["sent"] for x in secs); fail[s] = sum(x["sent"] - x["codes"].get("200", 0) for x in secs)
        by[s] = [[x["t"] - int(t0), x["sent"] - x["codes"].get("200", 0)] for x in secs if x["sent"] != x["codes"].get("200", 0)]
    pods.stop(); cr.stop(); rel = lambda t: t and round(t - t0, 1)
    first, last, seen, now, low = {}, {}, set(), {}, {z: 99 for z in "abc"}
    for t, e, p in pods.log:
        u, l = p["metadata"]["uid"], lab(p); leaving = e == "DELETED" or p["metadata"].get("deletionTimestamp"); key = l.get("zone-key", "canary")
        if t < t0: (now.pop(u, None) if leaving else now.__setitem__(u, (key, ok(p)))); continue
        if l["version"] == new and not leaving: first.setdefault(key, rel(t))
        if l["version"] == new and leaving: last[f"{key}:new"] = rel(t)
        if l["version"] == old and leaving and u not in seen: seen.add(u); last[f"{key}:old"] = rel(t)
        now.pop(u, None) if leaving else now.__setitem__(u, (key, ok(p)))
        for z in low: low[z] = min(low[z], sum(r for q, r in now.values() if q == z))
    end = {z: sorted({lab(p)["version"] for p in alive() if lab(p).get("zone-key", "canary") == z}) for z in ("canary", "a", "b", "c")}
    steps = []
    for t, _, o in cr.log:
        s = o.get("status", {}); x = [s.get("phase"), s.get("versions"), s.get("message")] if d == "N" else ["-", o["spec"].get("rollout", {}).get("versions"), o["spec"]["version"]]
        if t >= t0 and x[0] and (not steps or steps[-1][1:] != x): steps.append([rel(t), *x])
    order = all(z in first for z in "abc") and all(first[y] >= last.get(f"{x}:old", 1e9) for x, y in ("ab", "bc"))
    r = {"new": new, "acted_s": rel(acted), "killed": hit, "done_s": rel(done), "first_new_pod_s": first, "last_pod_left_s": last, "one_zone_at_a_time": order, "end": end, "min_ready_per_zone": low, "sent": sent, "failed": fail, "failed_by_second": by, "steps": steps}
    if d == "N":
        share = sum(fail.values()) / sum(sent.values())
        r["pass"] = {"canary-bad": lambda: {"no_zone_ran_it": not set("abc") & set(first), "back_in_180s": bool(done) and done - t0 <= 180 and end == {z: [old] for z in end}},
                     "late-bad": lambda: {"b_and_c_never_ran_it": not set("bc") & set(first), "back_in_240s": bool(done) and done - t0 <= 240 and end == {z: [old] for z in end}}}.get(case, lambda: {"one_zone_at_a_time": order, "all_new": bool(done) and end == {z: [new] for z in end}, "failed_at_most_0.1%": share <= 0.001})()
    if case == "reclaim":
        deps.stop(); pol.stop(); made, on, during, turned = {}, [], [], {}
        for t, e, o in deps.log:
            if o["metadata"]["name"].endswith("-temp"): made.setdefault(o["metadata"]["name"], set()).add(o["metadata"]["uid"])
        for t, e, o in pol.log:
            x = next((c["status"] == "True" for c in o.get("status", {}).get("conditions", []) if c["type"] == "Reclaiming"), None)
            if x is not None and (not on or on[-1][1] != x): on.append([rel(t), x])
        for s in steps:
            for z, v in (s[2] or {}).items():
                if v == new: turned.setdefault(z, s[0])
        r |= {"reclaiming": on, "temporary_made": {q: len(v) for q, v in made.items()}, "zone_turned_s": turned}
        r["pass"] |= {"temporary_made_once": bool(made) and all(len(v) == 1 for v in made.values()), "no_zone_started_during_the_reclaim": any(x for _, x in on) and not any(next((x for a, x in reversed(on) if a <= t), False) for t in turned.values())}; give_back()
    save(d, case, n, r)

def save(d, case, n, r):
    r = {"design": d, "case": case, "run": n, **r}; os.makedirs(OUT, exist_ok=True); json.dump(r, open(f"{OUT}/{d}-{case}-{n}.json", "w"), ensure_ascii=False)
    print({x: r[x] for x in ("seconds_to_ready", "done_s", "first_new_pod_s", "one_zone_at_a_time", "end", "failed") if x in r}, r.get("pass"), flush=True)

if __name__ == "__main__":
    if sys.argv[1] != "all": one(sys.argv[1], sys.argv[2], int(sys.argv[3])); sys.exit()
    for n in (1, 2, 3):
        for d, case in PLAN:
            if not os.path.exists(f"{OUT}/{d}-{case}-{n}.json"): one(d, case, n)
