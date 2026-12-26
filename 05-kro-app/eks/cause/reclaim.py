#!/usr/bin/env python3
"""Why did 139 queries fail in the first reclaim of part 5? The same reclaim again, with more to look at. See the last part of ../../CRITERIA.md.
usage: measure.sh ARM NUMBER | all | dry          run from the root of the repository
Raw records go to $WORK/raw/ARM-NUMBER and hold addresses and node names. analyse.py makes the files in results/eks-cause from them."""
import importlib.util, json, os, random, sys, threading, time
HERE = os.path.dirname(os.path.abspath(__file__)); sys.path.insert(0, f"{HERE}/../../../bench")
spec = importlib.util.spec_from_file_location("part5", f"{HERE}/../run.py"); P5 = importlib.util.module_from_spec(spec); spec.loader.exec_module(P5)
import account, fare, strike
from run import AZ, E, aws, items, k, log, ready, sh
NS, RAW = "fare", f"{E['WORK']}/raw"
ARMS = {"before": {"image": "reclaim-before"},                      # the controller that copied every label
        "after": {"image": "reclaim-after"},                        # only the labels that select Pods
        "deadline": {"image": "reclaim-before", "long": 70},        # like before, but the last moment to move a query Pod is 35 s after the notice, not 55 s
        "no-kill": {"image": "reclaim-before", "kill": False},      # like before, but nobody kills the two controllers
        "dry": {"image": "reclaim-after"}}                          # everything but the notice, to see that the records are complete
SEED, MOST, BUDGET = 20261226, 13, 14.0
def order():
    """Every block has each of its arms once, in a random order."""
    r, out = random.Random(SEED), []
    for n, block in enumerate((["before", "after"], ["before", "after", "deadline", "no-kill"], ["before", "after", "deadline", "no-kill"], ["deadline"]), 1):
        r.shuffle(block); out += block
    seen = {}; return [(a, seen.setdefault(a, []).append(1) or len(seen[a])) for a in out]

def app(version, long):
    y = P5.app(version); a = "{name: query, min: 3, max: 40, longestRequestSeconds: 50}"; assert a in y
    return y.replace(a, a.replace("50}", f"{long}}}"))
def prepare(arm):
    """From no application node at all, with version v1 and the controller of this arm. Then it stands still while CloudTrail catches up."""
    P5.rate(0); k("delete", "spotapp", "fare", "-n", NS, "--ignore-not-found", "--wait=false")
    P5.wait(lambda: not P5.get("spotapp", "fare") and not P5.pods() and not fare.nodes(), 900, "an empty cluster", 5)
    k("set", "image", "deploy/reclaim-policy", "-n", NS, f"controller={E['IMAGE']}:{ARMS[arm]['image']}")
    k("rollout", "restart", "deploy/reclaim-policy", "deploy/zone-rollout", "-n", NS)
    for d in ("reclaim-policy", "zone-rollout"): sh("kubectl", "rollout", "status", f"deploy/{d}", "-n", NS, "--timeout=180s", t=200)
    k("apply", "-f", "-", inp=app("v1", ARMS[arm].get("long", 50)))
    P5.wait(lambda: P5.runs("v1") and P5.get("spotapp", "fare").get("status", {}).get("phase") == "Stable", 900, "17 ready Pods and phase Stable"); log("v1 is up for", arm)

def strikes(): p = f"{E['WORK']}/strikes.txt"; return len(open(p).read().split()) if os.path.exists(p) else 0
def refuse_unless_safe(ids):
    """One Spot node of this deployment in each of three zones, and never all Spot nodes that there are."""
    if strikes() >= MOST: raise PermissionError("no reclaims left")
    L = [i for x in fare.aws("ec2", "describe-instances", "--instance-ids", *ids)["Reservations"] for i in x["Instances"]]
    for i in L:
        t = {x["Key"]: x["Value"] for x in i["Tags"]}
        if t.get("Project") != E["NAME"] or t.get(f"kubernetes.io/cluster/{E['NAME']}") != "owned" or i.get("InstanceLifecycle") != "spot": raise PermissionError("a chosen node is not a Spot node of this deployment")
    if len(L) != 3 or len({i["Placement"]["AvailabilityZone"] for i in L}) != 3: raise PermissionError("not one node in each of three zones")
    spot = [n for n in fare.nodes() if fare.lab(n, "karpenter.sh/capacity-type") == "spot"]
    if len(spot) <= 3: raise PermissionError(f"these would be all {len(spot)} Spot nodes")
def reclaim(f, begins, kill, dry):
    """Everything slow happens while zone a is watched: choose, check, tag, copy the template, check again. FIS itself needs about 13 s from
    the request to the notice, so the request goes out with the first new Pod in zone b. Nothing carries the tag afterwards."""
    f["chosen"], ids, f["pods_on_them"] = fare.choose(1); left = strike.tagged()
    if left: raise strike.Refused(f"{len(left)} instances still carry the tag of another run")
    value, mine = f"run-{int(time.time())}-cause", None
    try:
        refuse_unless_safe(ids)
        sh("aws", "ec2", "create-tags", "--region", E["AWS_REGION"], "--resources", *ids, "--tags", f"Key={strike.TAG},Value={value}")
        mine = strike.copy_of(fare.NF["reclaim"], value); strike.verify(ids, value)
        f["prepared_at"] = time.time(); time.sleep(8); refuse_unless_safe(ids); f["b_begins"] = begin = P5.wait(begins, 120, "the first new Pod in zone b", .1)
        if dry: f["at"] = time.time(); return
        open(f"{E['WORK']}/strikes.txt", "a").write(f"{int(time.time())}\n")
        exp, f["at"] = fare.experiment(mine)
        if kill:
            time.sleep(max(0, f["at"] + 6 - time.time())); k("delete", "pod", "-n", NS, "-l", "app in (zone-rollout,reclaim-policy)", "--grace-period=0", "--force", "--wait=false"); f["killed_at"] = time.time()
        got = strike.resolved(exp)
        if got != set(ids): f["error"] = "FIS took other instances than the chosen ones"
        log("notice", round(f["at"] - begin, 1), "s after the first new Pod in zone b")
    finally:
        strike.quietly("ec2", "delete-tags", "--resources", *ids, "--tags", f"Key={strike.TAG},Value={value}")
        if mine: strike.quietly("fis", "delete-experiment-template", "--id", mine)

def lines(text):
    for x in text.splitlines():
        try: yield json.loads(x)
        except ValueError: pass
def probe(a, b):
    p = next(x["metadata"]["name"] for x in items("pods", "-n", "probe", "-l", "app=probe-pods") if ready(x)); out = []
    while a < b: out += json.loads(sh("kubectl", "get", "--raw", f"/api/v1/namespaces/probe/pods/{p}:9102/proxy/log?from={a}&to={min(b, a + 60) - .001}", t=60)); a += 60   # in pieces, the tunnel is slow
    return out
def measure(arm, n, dry=False):
    d = f"{RAW}/{arm}-{n}"; os.makedirs(d, exist_ok=True); fare.PODS.clear(); book = P5.epoch(); P5.rate(P5.RPS); old = P5.settle()
    if old != "v1": raise SystemExit(f"starts from {old}, not v1")
    W = {x: P5.Watch(*a) for x, a in {"pods": ("pods", "-l", "app=fare"), "zonerollout": ("zonerollout", "fare"), "policy": ("reclaimpolicy", "fare"), "deployments": ("deploy", "-l", "app=fare"), "nodes": ("nodes", "-l", "zonal.lab/pool=app"), "slices": ("endpointslices", "-l", "kubernetes.io/service-name in (query,book)"), "budgets": ("pdb",), "pool": ("nodepool", "app")}.items()}
    time.sleep(4); t0 = time.time(); P5.want("v2"); log("==", arm, n, "v1 -> v2"); f, th, done = {}, None, None
    def begins(): return next((t for t, _, p in list(W["pods"].log) if t >= t0 and p["metadata"]["labels"].get("role") == "main" and p["metadata"]["labels"].get("zone-key") == "b" and p["metadata"]["labels"]["version"] == "v2"), None)
    def fault():
        try: reclaim(f, begins, ARMS[arm].get("kill", True), dry)
        except BaseException as e: f["error"] = repr(e)[:300]; log("FAULT FAILED", f["error"])
    while time.time() < t0 + 1200:
        if not th and any(t >= t0 and (o.get("status") or {}).get("phase") == "Soaking" for t, _, o in list(W["zonerollout"].log)): th = threading.Thread(target=fault, daemon=True); th.start()
        try: s = P5.get("spotapp", "fare").get("status", {})
        except (RuntimeError, ValueError): continue
        if s.get("phase") == "Stable" and s["versions"]["c"] == "v2" and P5.runs("v2") or s.get("phase") == "RolledBack": done = time.time(); break
        if f.get("error"): break
        time.sleep(1)
    if th: th.join()
    time.sleep(5); stop = time.time()
    for w in W.values(): w.stop()
    since = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(t0 - 5)); put = lambda name, x: json.dump(x, open(f"{d}/{name}.json", "w"))
    for name, w in W.items(): put(name, w.log)
    put("client", {z: fare.result(z, t0, stop - 3)["seconds"] for z in "abc"}); put("probe", probe(t0 - 5, stop))
    put("failures", {z: [x for x in lines(k("logs", fare.pod("load", z), "-n", NS, "-c", "istio-proxy", f"--since-time={since}")) if "attempts" in x or "flags" in x] for z in "abc"})
    put("karpenter", [x for p in items("pods", "-n", "karpenter") for x in lines(k("logs", p["metadata"]["name"], "-n", "karpenter", f"--since-time={since}")) if "preferred Topology" not in x.get("message", "")])
    put("controller", {p["metadata"]["name"]: k("logs", p["metadata"]["name"], "-n", NS, f"--since-time={since}") for a in ("reclaim-policy", "zone-rollout") for p in items("pods", "-n", NS, "-l", f"app={a}")})
    put("meta", {"arm": arm, "run": n, "t0": t0, "stop": stop, "done": done, "phase": s.get("phase"), "fault": f, "ledger": fare.check(book, "abc"), "zones": AZ, "place": len(os.listdir(RAW))}); P5.rate(0)
    if not dry: P5.risky(t0)
    log("done", arm, n, {"seconds": done and round(done - t0), "failed": sum(P5.failed(x) for z in json.load(open(f"{d}/client.json")).values() for q in ("query", "book") for x in z.get(q, []))}, f.get("error", ""))

def audit(arm, n):
    """Who created and deleted what. The log reaches CloudWatch some minutes late, so this comes after the wait for CloudTrail."""
    d = f"{RAW}/{arm}-{n}"; m = json.load(open(f"{d}/meta.json")); rows, a, end = [], int(m["t0"]) - 5, int(m["stop"]) + 1
    q = '''fields @message | filter @logStream like /^kube-apiserver-audit/ and stage = "ResponseComplete" and verb in ["create", "delete", "deletecollection", "update", "patch"]
      and (objectRef.resource in ["pods", "nodes", "nodeclaims", "nodepools", "endpointslices", "poddisruptionbudgets"] or objectRef.resource = "deployments" and objectRef.namespace = "fare") | sort @timestamp asc | limit 10000'''
    while a < end:
        i = aws("logs", "start-query", "--log-group-name", f"/aws/eks/{E['NAME']}/cluster", "--start-time", str(a), "--end-time", str(min(a + 29, end)), "--query-string", q)["queryId"]
        while (r := aws("logs", "get-query-results", "--query-id", i))["status"] in ("Scheduled", "Running"): time.sleep(1)
        if r["status"] != "Complete" or len(r["results"]) >= 10000: raise RuntimeError(f"audit query {r['status']}, {len(r['results'])} rows")
        for row in r["results"]:
            x = json.loads(next(c["value"] for c in row if c["field"] == "@message")); o = x.get("responseObject") or {}
            rows.append({"t": x["requestReceivedTimestamp"], "user": x["user"]["username"], "verb": x["verb"], "code": x.get("responseStatus", {}).get("code"), "ref": x.get("objectRef", {}), "name": (o.get("metadata") or {}).get("name"), "labels": (o.get("metadata") or {}).get("labels"), "agent": x.get("userAgent", "")[:60]})
        a += 30
    json.dump(rows, open(f"{d}/audit.json", "w")); log("audit", arm, n, len(rows), "calls")

if __name__ == "__main__":
    os.makedirs(RAW, exist_ok=True); P5.OUT = os.environ.get("OUT", f"{HERE}/../../results/eks-cause"); os.makedirs(P5.OUT, exist_ok=True)
    if sys.argv[1] == "order": print(*order(), sep="\n"); sys.exit()
    if sys.argv[1] == "dry": prepare("after"); time.sleep(130); measure("dry", 1, dry=True); time.sleep(300); audit("dry", 1); sys.exit()
    todo = order() if sys.argv[1] == "all" else [(sys.argv[1], int(sys.argv[2]))]; last = None
    for arm, n in todo:
        if os.path.exists(f"{RAW}/{arm}-{n}/meta.json"): continue
        spent = json.loads(sh("python3", f"{HERE}/../../../scripts/06-cost.py", "total", t=90))["total_usd"]
        if spent + 1.5 > BUDGET: raise SystemExit(f"stops before {arm} {n}: {spent} USD spent")
        log("spent", spent, "USD, reclaims so far", strikes()); prepare(arm); up = time.time(); P5.account_ok()
        for x in sorted(os.listdir(RAW)):
            if not os.path.exists(f"{RAW}/{x}/audit.json"): audit(*x.rsplit("-", 1))
        time.sleep(max(0, up + 540 - time.time()))   # as long without load for the first run as for the others
        measure(arm, n); last = arm, n
    P5.account_ok(); audit(*last)
