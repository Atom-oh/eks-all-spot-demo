#!/usr/bin/env python3
"""One run, or all of them: takes half of a reclaim, kills the controller there, and watches from outside what happens next.
usage: run.py G|P none|leader|both|crash|late-start|delete N      one run -> ../results/kind/P-leader-1.json
       run.py more                                               the additional runs: the second node opens after 60 seconds
       run.py all                                                every run of CRITERIA.md that has no result yet, G and P in turns"""
import json, os, re, subprocess, sys, threading, time, urllib.request
HERE = os.path.dirname(os.path.abspath(__file__)); os.chdir(HERE)
os.environ["KUBECONFIG"] = f"{HERE}/.work/kubeconfig"
NODE, NS, OUT, PORT = "reclaim-policy-control-plane", "fare", "../results/kind", 15000
AWS = dict(os.environ, AWS_ACCESS_KEY_ID="x", AWS_SECRET_ACCESS_KEY="x", AWS_REGION="ap-northeast-2", AWS_ENDPOINT_URL=f"http://127.0.0.1:{PORT}")
AWS.pop("AWS_PROFILE", None)
SPLIT, FIRST = 30, 3          # seconds until the second node opens, and how many may move before that
KILL = ("leader", "leader-long", "both")
PLAN = [("none", 3), ("leader", 5), ("both", 3)], [("crash", 3), ("late-start", 3), ("delete", 3)]

def sh(*a, inp=None, check=True, env=None):
    r = subprocess.run(a, input=inp, capture_output=True, text=True, env=env)
    if check and r.returncode: raise RuntimeError(f"{' '.join(a)[:200]}: {r.stderr[:500]}")
    return r.stdout
k = lambda *a, **o: sh("kubectl", "-n", NS, *a, **o)
def get(*a):
    s = k("get", *a, "-o", "json", "--ignore-not-found"); return json.loads(s) if s.strip() else None
def items(*a): return (get(*a) or {}).get("items", [])
def wait(f, limit, what, every=0.25):
    end = time.time() + limit
    while time.time() < end:
        if (x := f()): return x
        time.sleep(every)
    raise RuntimeError(f"gave up waiting for: {what}")
node = {x: sh("kubectl", "get", "node", "-l", f"lab={x}", "-o", "name").strip() for x in ("victim", "stay", "late")}
def slots(x, n): sh("kubectl", "patch", node[x], "--subresource=status", "--type=json", "-p", json.dumps([{"op": "add", "path": "/status/capacity/demo.lab~1slot", "value": str(n)}, {"op": "add", "path": "/status/allocatable/demo.lab~1slot", "value": str(n)}]))
def patch_node(x, p): sh("kubectl", "patch", node[x], "--type=merge", "-p", json.dumps(p))

class Watch(threading.Thread):
    """Everything the API server says about some objects, with the time at which we heard it."""
    def __init__(s, *a):
        super().__init__(daemon=True); s.log = []; s.p = subprocess.Popen(["kubectl", "-n", NS, "get", *a, "-w", "--output-watch-events", "-o", "json"], stdout=subprocess.PIPE, text=True); s.start()
    def run(s):
        d, buf = json.JSONDecoder(), ""
        while (c := os.read(s.p.stdout.fileno(), 1 << 16).decode(errors="replace")):
            buf += c
            while buf.strip():
                try: o, n = d.raw_decode(buf.lstrip())
                except ValueError: break
                buf = buf.lstrip()[n:]; s.log.append((time.time(), o["type"], o["object"]))
    def stop(s): s.p.terminate()

class Inflight(threading.Thread):
    """Requests that every Pod is working on, once a second, asked of the Pods themselves (their own average over 3 seconds)."""
    def __init__(s):
        super().__init__(daemon=True); s.log, s.on = [], True; s.p = subprocess.Popen(["kubectl", "proxy", "--port=15001"], stdout=subprocess.DEVNULL); s.start()
    def run(s):
        time.sleep(1)
        while s.on:
            t, now = time.time(), {}
            def ask(p):
                try:
                    m = urllib.request.urlopen(f"http://127.0.0.1:15001/api/v1/namespaces/{NS}/pods/{p}:9100/proxy/metrics", timeout=1).read().decode(); now[p] = round(float(re.search(r"^fare_inflight (\S+)", m, re.M)[1]), 1)
                except Exception: pass
            l = [threading.Thread(target=ask, args=(p["metadata"]["name"],)) for p in items("pods", "-l", "app=fare") if ok(p)]
            [x.start() for x in l]; [x.join() for x in l]; s.log.append((t, now)); time.sleep(max(0, t + 1 - time.time()))
    def stop(s): s.on = False; s.join(); s.p.terminate()

ok = lambda p: any(c["type"] == "Ready" and c["status"] == "True" for c in p.get("status", {}).get("conditions", []))
BASE = {}

def reset(ctl):
    for d in ("guard", "reclaim-policy"): k("delete", "deploy", d, "--ignore-not-found", "--wait=true")
    if get("reclaimpolicy", "fare"):
        k("patch", "reclaimpolicy", "fare", "--type=merge", "-p", '{"metadata":{"finalizers":null}}'); k("delete", "reclaimpolicy", "fare", "--ignore-not-found")
    k("delete", "lease", "guard", "reclaim-policy", "--ignore-not-found"); k("delete", "deploy", "query-a-temp", "query-a", "--ignore-not-found"); k("delete", "pdb", "query-a", "--ignore-not-found")
    sh("kubectl", "delete", "nodepool", "app", "--ignore-not-found")
    k("delete", "pods", "-l", "app in (fare,guard,reclaim-policy)", "--grace-period=0", "--force", "--ignore-not-found")
    for x in node: patch_node(x, {"metadata": {"annotations": {"zonal.lab/notice": None, "zonal.lab/counted": None}, "labels": {"topology.kubernetes.io/zone": "kind-a"}}, "spec": {"unschedulable": x == "late" or None}})
    sh("kubectl", "label", "node", NODE, "topology.kubernetes.io/zone=kind-a", "--overwrite")
    slots("victim", 6); slots("stay", 3); slots("late", 16)
    k("apply", "-f", "app.yaml")
    if ctl == "G": k("apply", "-f", "temp.yaml")
    wait(lambda: not [p for p in items("pods", "-l", "app=fare")], 40, "old Pods to go")
    k("scale", "deploy", "query-a", "--replicas=9")
    wait(lambda: sum(ok(p) for p in items("pods", "-l", "app=fare,role=main")) == 9, 60, "9 ready Pods")
    BASE.update(pool=json.loads(sh("kubectl", "get", "nodepool", "app", "-o", "json"))["spec"]["disruption"]["budgets"])

def controller(ctl, case, queue):
    env = [f"QUEUE_URL=http://sqs:5000/123456789012/{queue}", "AWS_ENDPOINT_URL=http://sqs:5000", "AWS_ACCESS_KEY_ID=x", "AWS_SECRET_ACCESS_KEY=x", "AWS_REGION=ap-northeast-2"]
    name = {"G": "guard", "P": "reclaim-policy"}[ctl]
    f = {"G": "../../app-manifests/fare/guard.yaml", "P": "../config/controller.yaml"}[ctl]
    y = open(f).read().replace("${IMAGE}:${TOOLS_TAG}", "spot-app:part1").replace("${CONTROLLER_IMAGE}", "reclaim-policy:part4").replace("${GUARD_QUEUE_URL}", "")
    y = y.replace("replicas: 2", "replicas: 0")
    k("apply", "-f", "-", inp=y); k("set", "env", f"deploy/{name}", *env, *(["CRASH_AFTER_EVICT=1"] if case == "crash" else []))
    if ctl == "P": k("apply", "-f", "../config/policy.yaml")
    return name

def start(name):
    k("scale", "deploy", name, "--replicas=2"); wait(lambda: (get("deploy", name)["status"].get("readyReplicas") == 2) and (get("lease", name) or {}).get("spec", {}).get("holderIdentity"), 60, "two controllers and a leader")

def pids(name):
    out = {}
    for p in items("pods", "-l", f"app={name}"):
        c = p["status"]["containerStatuses"][0]["containerID"].split("//")[1]
        out[p["metadata"]["name"]] = sh("docker", "exec", NODE, "crictl", "inspect", "-o", "go-template", "--template", "{{.info.pid}}", c).strip()
    return out

def one(ctl, case, n):
    print(f"== {ctl} {case} {n}", flush=True); reset(ctl)
    queue = f"q{int(time.time())}"
    pf = subprocess.Popen(["kubectl", "-n", NS, "port-forward", "svc/sqs", f"{PORT}:5000"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        time.sleep(1); url = json.loads(wait(lambda: sh("aws", "sqs", "create-queue", "--queue-name", queue, env=AWS, check=False), 15, "the queue"))["QueueUrl"]
        name = controller(ctl, case, queue)
        start(name); BASE["pdb"] = wait(lambda: get("pdb", "query-a"), 20, "the budget")["spec"]
        if case == "late-start": k("scale", "deploy", name, "--replicas=0"); wait(lambda: not items("pods", "-l", f"app={name}"), 30, "the controllers to stop")
        return measure(ctl, case, n, name, url)
    finally: pf.terminate()

def measure(ctl, case, n, name, url):
    load = f"/api/v1/namespaces/{NS}/pods/{items('pods', '-l', 'app=load')[0]['metadata']['name']}:9100/proxy"
    plan = lambda rps: sh("kubectl", "create", "--raw", load + "/plan", "-f", "-", inp=json.dumps([{"at": time.time(), "rps": rps, "ramp": 0}]))
    split = 60 if case == "leader-long" else SPLIT; busy = Inflight() if case == "leader-long" else None
    plan(700); proc = pids(name) if case in KILL else {}
    pods, lease = Watch("pods", "-l", "app=fare"), Watch("lease", name); time.sleep(6)
    victim = node["victim"].split("/")[1]; first = {p["metadata"]["uid"] for _, _, p in pods.log if p["spec"].get("nodeName") == victim}
    assert len(first) == 6, first
    slots("stay", 3 + FIRST); time.sleep(1); t0 = time.time(); iso = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(t0))
    sh("aws", "sqs", "send-message", "--queue-url", url, "--message-body", json.dumps({"detail-type": "EC2 Spot Instance Interruption Warning", "time": iso, "detail": {"instance-id": victim, "instance-action": "terminate"}}), env=AWS)
    leaving = lambda: {p["metadata"]["uid"]: t for t, e, p in reversed(list(pods.log)) if p["metadata"]["uid"] in first and (e == "DELETED" or p["metadata"].get("deletionTimestamp"))}
    gone = lambda: {p["metadata"]["uid"] for _, e, p in list(pods.log) if e == "DELETED"} >= first
    acted = opened = cleared = done = None; end = t0 + 200
    while time.time() < end:
        now = time.time() - t0
        if case == "late-start" and not acted and now >= 20: acted = time.time(); k("scale", "deploy", name, "--replicas=2")
        if case in (*KILL, "delete") and not acted and len(leaving()) >= FIRST:
            time.sleep(2)
            if case == "delete": acted = time.time(); k("delete", "reclaimpolicy", "fare", "--wait=false")
            else:
                who = get("lease", name)["spec"]["holderIdentity"]; hit = [p for x, p in proc.items() if case == "both" or who.startswith(x)]
                sh("docker", "exec", NODE, "kill", "-9", *hit); acted = time.time()
        if not opened and now >= split: opened = time.time(); before = len([t for t in leaving().values() if t < opened]); patch_node("late", {"spec": {"unschedulable": None}})
        if opened and not cleared and gone(): cleared = time.time(); patch_node("victim", {"metadata": {"annotations": {"zonal.lab/notice": None, "zonal.lab/counted": None}}})
        if cleared:
            temp, pol = get("deploy", "query-a-temp"), get("reclaimpolicy", "fare")
            state = {"budget": (get("pdb", "query-a") or {}).get("spec") == (None if case == "delete" else BASE["pdb"]), "pool": json.loads(sh("kubectl", "get", "nodepool", "app", "-o", "json"))["spec"]["disruption"]["budgets"] == BASE["pool"],
                     "temporary": (temp or {}).get("spec", {}).get("replicas", 0) == 0, "ready9": sum(ok(p) and not p["metadata"].get("deletionTimestamp") for p in items("pods", "-l", "app=fare,role=main")) == 9,
                     "status": ctl == "G" or (pol is None if case == "delete" else pol is not None and not any(w.get("displaced") for w in pol["status"]["workloads"]))}
            if all(state.values()): done = time.time(); break
        time.sleep(0.2)
    time.sleep(max(0, t0 + split + 30 - time.time()) + 2.5); stop = time.time(); plan(0)
    secs = json.loads(sh("kubectl", "get", "--raw", f"{load}/result?from={int(t0)}&to={int(stop - 2)}"))["seconds"]
    pods.stop(); lease.stop()
    now, series = {}, []
    for t, e, p in pods.log:     # replay: how many Pods were ready and not on their way out
        if e == "DELETED" or p["metadata"].get("deletionTimestamp"): now.pop(p["metadata"]["uid"], None)
        else: now[p["metadata"]["uid"]] = (p["metadata"]["labels"]["role"], ok(p), p["metadata"]["uid"] in first)
        s = [sum(r for x, r, _ in now.values() if x == "main"), sum(r for x, r, _ in now.values() if x == "temp"), sum(f for *_, f in now.values())]
        if t >= t0 and (not series or series[-1][1:] != s): series.append([round(t - t0, 2), *s])
    left = sorted(round(t - t0, 2) for t in leaving().values()); rel = lambda t: t and round(t - t0, 2)
    stamp = lambda o: time.mktime(time.strptime(o["spec"]["renewTime"][:19], "%Y-%m-%dT%H:%M:%S")) - time.timezone + float("0" + o["spec"]["renewTime"][19:-1])
    base = acted if case in KILL else None
    took = next((t for t, _, o in lease.log if base and stamp(o) > base), None)
    sent = sum(s["sent"] for s in secs); good = sum(s["codes"].get("200", 0) for s in secs)
    r = {"controller": ctl, "case": case, "run": n, "notice": iso, "acted_s": rel(acted), "second_node_opened_s": rel(opened), "evicted_before_second_node": before, "over_evicted": before - FIRST,
         "termination_started_s": left, "takeover_s": took and round(took - base, 2), "min_ready": min(s[1] + s[2] for s in series), "end_state_s": rel(done), "end_state": state if cleared else None,
         "requests": sent, "failed": sent - good, "failed_by_second": [[s["t"] - int(t0), s["sent"] - s["codes"].get("200", 0)] for s in secs if s["sent"] != s["codes"].get("200", 0)], "ready_main_temp_left": series}
    r["controller_restarts"] = sum(p["status"]["containerStatuses"][0]["restartCount"] for p in items("pods", "-l", f"app={name}"))
    assert r["controller_restarts"] == {"leader": 1, "leader-long": 1, "both": 2, "crash": 1}.get(case, 0), f"not a valid run: {r['controller_restarts']} restarts"
    if busy: busy.stop(); r["inflight_by_pod"] = [[round(t - t0, 1), x] for t, x in busy.log if t >= t0 - 5]
    if ctl == "P": r["pass"] = {"over_evicted_0": r["over_evicted"] == 0, "all_left_in_120s": len(left) == 6 and left[-1] <= 120, "end_state_in_180s": bool(done) and done - t0 <= 180}
    os.makedirs(OUT, exist_ok=True); json.dump(r, open(f"{OUT}/{ctl}-{case}-{n}.json", "w"), ensure_ascii=False)
    open(f".work/{ctl}-{case}-{n}.log", "w").write(k("logs", "-l", f"app={name}", "--prefix", "--tail=-1", check=False))
    print({x: r[x] for x in ("over_evicted", "termination_started_s", "takeover_s", "min_ready", "failed", "end_state_s")}, r.get("pass"), flush=True)

if __name__ == "__main__":
    if sys.argv[1] not in ("all", "more"): one(sys.argv[1], sys.argv[2], int(sys.argv[3])); sys.exit()
    todo = [(c, case, n) for case, m in PLAN[0] for n in range(1, m + 1) for c in "GP"] + [("P", case, n) for case, m in PLAN[1] for n in range(1, m + 1)]
    if sys.argv[1] == "more": todo = [(c, "leader-long", n) for n in (1, 2, 3) for c in "GP"]
    for c, case, n in todo:
        if not os.path.exists(f"{OUT}/{c}-{case}-{n}.json"): one(c, case, n)
