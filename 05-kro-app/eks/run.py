#!/usr/bin/env python3
"""One rollout on the EKS cluster of part 1, watched from outside: real Spot nodes, Istio and the ledger in DynamoDB.
usage: measure.sh CASE NUMBER | all          cases: deploy good canary-bad late-bad reclaim
A run starts from whatever good version is there: good and reclaim go from v1 to v2 or back."""
import collections, json, os, subprocess, sys, threading, time
HERE = os.path.dirname(os.path.abspath(__file__)); sys.path.insert(0, f"{HERE}/../../bench")
import account, fare
from run import AZ, E, items, k, log, ready
from metrics import failed
from strike import strike
NS, OUT, SOAK, RPS = "fare", os.environ.get("OUT", f"{HERE}/../results/eks"), 30, 200
ROUND = ["reclaim", "good", "canary-bad", "late-bad"]; BAD = {"canary-bad": "v3-bad", "late-bad": "v4-late"}
get = lambda *a: json.loads(k("get", *a, "-n", NS, "-o", "json", "--ignore-not-found") or "null")
lab = lambda p: p["metadata"]["labels"]
gone = lambda p: bool(p["metadata"].get("deletionTimestamp"))
def pods(): return items("pods", "-n", NS, "-l", "app=fare")
def runs(version):
    ps = [p for p in pods() if not gone(p)]
    return len(ps) >= 17 and all(ready(p) and lab(p)["version"] == version for p in ps) and len({(lab(p)["svc"], lab(p).get("zone-key")) for p in ps}) == 8
def wait(f, limit, what, every=1):
    end = time.time() + limit
    while time.time() < end:
        if (x := f()): return x
        time.sleep(every)
    raise RuntimeError(f"gave up waiting for: {what}")
def reclaiming(p): return next((c["status"] == "True" for c in p.get("status", {}).get("conditions", []) if c["type"] == "Reclaiming"), None)

class Watch(threading.Thread):
    """Every change with the time it arrived. When the tunnel breaks the watch starts again and lists everything once more."""
    def __init__(s, *a): super().__init__(daemon=True); s.a, s.log, s.on, s.p = a, [], True, None; s.start()
    def run(s):
        while s.on:
            s.p = subprocess.Popen(["kubectl", "-n", NS, "get", *s.a, "-w", "--output-watch-events", "-o", "json"], stdout=subprocess.PIPE, stderr=subprocess.DEVNULL); d, buf = json.JSONDecoder(), b""
            while (c := os.read(s.p.stdout.fileno(), 1 << 16)):
                buf += c
                while buf.strip():
                    try: t = buf.decode().lstrip(); o, n = d.raw_decode(t)
                    except ValueError: break
                    buf = t[n:].encode(); s.log.append((time.time(), o["type"], o["object"]))
            if s.on: log("watch starts again:", s.a[0]); time.sleep(1)
    def stop(s): s.on = False; s.p.terminate()

def app(version):
    y = open(f"{HERE}/../app.yaml").read()
    for a, b in {"APP_TAG": version, "IMAGE": E["IMAGE"], "TABLE": E["TABLE"], "MESH": "true", "SOAK": str(SOAK), **{f"ZONE_{z.upper()}": E[f"ZONE_{z.upper()}"] for z in "abc"}}.items(): y = y.replace("${%s}" % a, b)
    return y.replace("  soakSeconds:", "  cpu: 400m\n  soakSeconds:")   # as in part 1
def rate(rps):
    for z in "abc": fare.plan(z, [{"at": time.time(), "rps": rps}])
def epoch():
    i = f"{int(time.time())}"
    for z in "abc": fare.call("load", "/epoch", {"id": i, "sale": 6, "regular": 20, "seats": 400}, z)
    return i
def want(version): k("patch", "spotapp", "fare", "-n", NS, "--type=merge", "-p", json.dumps({"spec": {"version": version}}))

def settle(limit=1500):
    """The same start for every run: one good version everywhere, smallest size, no reclaim, nothing failing for 20 s."""
    t0, since, told = time.time(), None, 0
    while time.time() - t0 < limit:
        t, why = time.time(), []
        try:
            a = get("spotapp", "fare"); st, old = a.get("status", {}), a["spec"]["version"]
            if st.get("phase") == "RolledBack": old = st["versions"]["a"]; want(old); why.append("wish back to " + old)
            elif st.get("phase") != "Stable" or not runs(old): why.append(f"phase {st.get('phase')}")
            if any(map(gone, pods())): why.append("Pods still leaving")
            for d in items("deploy", "-n", NS, "-l", "app=fare"):
                n = d["metadata"]["name"]; w = {"query": 3, "book": 2}.get(n.split("-")[0])
                if "temp" in n or (d["spec"]["replicas"], d["status"].get("readyReplicas"), d["status"].get("replicas")) != (w, w, w): why.append(f"{n} {d['status'].get('readyReplicas')}/{d['spec']['replicas']}")
            if reclaiming(get("reclaimpolicy", "fare")) is not False: why.append("reclaim")
            N = fare.nodes(); spot = {AZ[fare.lab(n, "topology.kubernetes.io/zone")] for n in N if fare.lab(n, "karpenter.sh/capacity-type") == "spot"}
            if len(spot) < 3 or not all(ready(n) and not gone(n) and not n["spec"].get("unschedulable") and not any(x["key"].startswith("karpenter.sh/") for x in n["spec"].get("taints", [])) for n in N): why.append("nodes")
            for z in "abc":
                s = fare.result(z, t - 23, t - 3)["seconds"]
                if sum(failed(x) for q in ("query", "book") for x in s.get(q, [])) or len(s.get("query", [])) < 20: why.append(f"load {z}")
        except (RuntimeError, ValueError, KeyError) as e: why.append("no answer: " + repr(e)[-100:])
        if why: since = None
        else: since = since or t
        if since and t - since >= 20: log("settled after", round(t - t0), "s on", old); return old
        if why and t - told >= 60: told = t; log("settling:", "; ".join(why)[:230])
        time.sleep(4)
    raise SystemExit("did not settle: " + "; ".join(why))

RISKY = f"{E['WORK']}/risky.txt"
def account_ok(final=False):
    """Before the next reclaim: did the last one slow down anybody else's EC2 calls? CloudTrail is up to 15 minutes late."""
    if not os.path.exists(RISKY): return
    a, b = json.load(open(RISKY)); left = b + account.LATE - time.time()
    if left > 0: log("waiting", round(left), "s for CloudTrail"); time.sleep(left)
    ev = account.read(a, b); ours, others = account.throttled(ev, E["NAME"]); log("account check:", len(ev), "EC2 calls, throttled: ours", ours, "others", len(others))
    if not ev or others: raise SystemExit(f"ABORT: {others[:5] or 'no events at all'}")
    json.dump({"ec2_calls_seen": len(ev), "throttled_ours": ours, "throttled_others": len(others)}, open(f"{OUT}/account-{time.strftime('%H%M', time.gmtime(b))}.json", "w")); os.remove(RISKY)
def risky(t0): json.dump([json.load(open(RISKY))[0] if os.path.exists(RISKY) else t0, time.time()], open(RISKY, "w"))   # from the first call that nobody has looked at yet
STRIKES = f"{E['WORK']}/strikes.txt"
def allowed(ids):
    """At most four reclaims for this whole part (one before and three after the repair, see CRITERIA.md), and only nodes that this deployment made."""
    n = len(open(STRIKES).read().split()) if os.path.exists(STRIKES) else 0
    if n >= 4: raise PermissionError("four reclaims are done, more need the agreement of the owner")
    L = [i for x in fare.aws("ec2", "describe-instances", "--instance-ids", *ids)["Reservations"] for i in x["Instances"]]
    for i in L:
        t = {x["Key"]: x["Value"] for x in i["Tags"]}
        if t.get("Project") != E["NAME"] or t.get(f"kubernetes.io/cluster/{E['NAME']}") != "owned" or i.get("InstanceLifecycle") != "spot": raise PermissionError("a chosen node is not a Spot node of this deployment")
    if len(L) != 3 or len({i["Placement"]["AvailabilityZone"] for i in L}) != 3: raise PermissionError("not one node in each of three zones")
    open(STRIKES, "a").write(f"{int(time.time())}\n")

def deploy(n):
    rate(0); k("delete", "spotapp", "fare", "-n", NS, "--ignore-not-found", "--wait=false")
    wait(lambda: not get("spotapp", "fare") and not pods() and not fare.nodes(), 900, "an empty cluster", 5)
    w = Watch("pods", "-l", "app=fare"); time.sleep(2); t0 = time.time(); k("apply", "-f", "-", inp=app("v1")); log("applied one SpotApp")
    wait(lambda: runs("v1") and get("spotapp", "fare").get("status", {}).get("phase") == "Stable", 900, "17 ready Pods and phase Stable"); took = round(time.time() - t0, 1); w.stop()
    made = {}
    for r in ("zonerollouts.demo.lab", "reclaimpolicies.demo.lab", "deployments.apps", "scaledobjects.keda.sh", "horizontalpodautoscalers.autoscaling", "rollouts.argoproj.io", "analysistemplates.argoproj.io", "services", "poddisruptionbudgets.policy", "destinationrules.networking.istio.io", "virtualservices.networking.istio.io"):
        made[r] = len([x for x in items(r, "-n", NS) if not x["metadata"]["name"].startswith(("load", "zone-rollout", "reclaim-policy"))])
    nodes = collections.Counter(fare.lab(x, "karpenter.sh/capacity-type") for x in fare.nodes())
    risky(t0); save("deploy", n, {"seconds_to_ready": took, "applied": 1, "made": made, "nodes": dict(nodes), "pass": {"ready_in_600s": took <= 600}})

def one(case, n):
    log("==", case, n)
    if case == "deploy": return deploy(n)
    if case == "reclaim": account_ok()
    book = epoch(); rate(RPS); old = settle(); new = BAD.get(case) or ("v2" if old == "v1" else "v1")
    P, R, Q, X = Watch("pods", "-l", "app=fare"), Watch("zonerollout", "fare"), Watch("reclaimpolicy", "fare"), Watch("deploy", "-l", "app=fare"); time.sleep(3); t0 = time.time(); want(new); log("version", old, "->", new); done, f = None, {}
    def fault():
        try:
            names, ids, f["pods_on_them"] = fare.choose(1); f["nodes"] = len(names); allowed(ids); f["id"], f["at"] = strike(fare.NF["reclaim"], ids, fare.experiment); time.sleep(max(0, f["at"] + 6 - time.time()))
            k("delete", "pod", "-n", NS, "-l", "app in (zone-rollout,reclaim-policy)", "--grace-period=0", "--force", "--wait=false"); f["killed_at"] = time.time(); log("notice for", len(names), "nodes, both controllers killed")
        except BaseException as e: f["error"] = repr(e)[:300]; log("FAULT FAILED", f["error"])
    th = None
    while time.time() < t0 + 1200:
        if case == "reclaim" and not th and any(lab(p).get("role") == "main" and lab(p).get("zone-key") == "b" and lab(p)["version"] == new for _, _, p in list(P.log)): th = threading.Thread(target=fault, daemon=True); th.start()
        try: s = get("spotapp", "fare").get("status", {})
        except (RuntimeError, ValueError): continue
        if s.get("phase") == "Stable" and s["versions"]["c"] == new and runs(new) or s.get("phase") == "RolledBack" and runs(old): done = time.time(); break
        if f.get("error"): break
        time.sleep(1)
    if th: th.join()
    time.sleep(5); stop = time.time()
    for w in (P, R, Q, X): w.stop()
    per = {z: fare.result(z, t0, stop - 3)["seconds"] for z in "abc"}; rel = lambda t: t and round(t - t0, 1); sent, fail, by, answers = {}, {}, {}, collections.Counter()
    for q in ("query", "book"):
        x = [s for z in per for s in per[z].get(q, [])]; sent[q] = sum(s["sent"] for s in x); fail[q] = sum(map(failed, x)); by[q] = collections.Counter()
        for s in x:
            if failed(s): by[q][s["t"] - int(t0)] += failed(s)
            for key, v in s["server"].items(): answers[key.split("|")[-1]] += v
        by[q] = sorted(by[q].items())
    first, last, now, seen, low = {}, {}, {}, set(), {z: 99 for z in "abc"}
    for t, e, p in P.log:
        u, l = p["metadata"]["uid"], lab(p); leaving = e == "DELETED" or gone(p); key = l.get("zone-key", "canary")
        now.pop(u, None) if leaving else now.__setitem__(u, (key, ready(p)))
        if t < t0: continue
        if l["version"] == new and not leaving: first.setdefault(key, rel(t))
        if l["version"] == old and leaving and u not in seen: seen.add(u); last[f"{key}:old"] = rel(t)
        for z in low: low[z] = min(low[z], sum(r for q, r in now.values() if q == z))
    end = {z: sorted({lab(p)["version"] for p in pods() if not gone(p) and lab(p).get("zone-key", "canary") == z}) for z in ("canary", "a", "b", "c")}
    steps, turned, recl = [], {}, []
    for t, _, o in R.log:
        s = o.get("status", {}); x = [s.get("phase"), s.get("versions"), s.get("message")]
        for z, v in (s.get("versions") or {}).items():
            if t >= t0 and v == new: turned.setdefault(z, rel(t))
        if t >= t0 and x[0] and (not steps or steps[-1][1:] != x): steps.append([rel(t), *x])
    for t, _, o in Q.log:
        r = reclaiming(o)
        if r is not None and (not recl or recl[-1][1] != r): recl.append([rel(t), r])
    held = lambda t: next((r for a, r in reversed(recl) if a <= t), False)
    order = all(z in first for z in "abc") and all(first[y] >= last.get(f"{x}:old", 1e9) for x, y in ("ab", "bc")); share = sum(fail.values()) / max(1, sum(sent.values()))
    expected = 3 * RPS * (int(stop - 3) - int(t0)); led = fare.check(book, "abc"); ok_end = lambda v: bool(done) and end == {z: [v] for z in end}
    r = {"old": old, "new": new, "done_s": rel(done), "first_new_pod_s": first, "last_pod_left_s": last, "one_zone_at_a_time": order, "end": end, "min_ready_per_zone": low, "sent": sent, "failed": fail, "failed_pct": round(100 * share, 3), "failed_by_second": by, "answers_per_version": dict(answers), "zone_turned_s": turned, "reclaiming": recl, "steps": steps,
         "fault": {q: rel(v) if q.endswith("at") else v for q, v in f.items() if q != "id"}, "ledger": led, "load_ok": sum(sent.values()) >= 0.99 * expected}
    good = {"one_zone_at_a_time": order, "all_new": ok_end(new), "failed_at_most_0.1%": share <= 0.001}
    r["pass"] = {"canary-bad": {"no_zone_ran_it": not set("abc") & set(first), "back_in_240s": ok_end(old) and done - t0 <= 240}, "late-bad": {"b_and_c_never_ran_it": not set("bc") & set(first), "back_in_360s": ok_end(old) and done - t0 <= 360},
                 "reclaim": good | {"no_zone_started_during_the_reclaim": any(x for _, x in recl) and not any(held(t) for t in turned.values())}}.get(case, good) | {"ledger": led["ok"]}
    if case == "reclaim":
        risky(t0); made = collections.defaultdict(set)
        for _, _, o in X.log:
            if o["metadata"]["name"].endswith("-temp"): made[o["metadata"]["name"]].add(o["metadata"]["uid"])
        r["temporary_made"] = {q: len(v) for q, v in sorted(made.items())}; r["controller"] = get("deploy", "reclaim-policy")["spec"]["template"]["spec"]["containers"][0]["image"].split(":")[-1]
    if f.get("error") or not r["load_ok"]: r["void"] = f.get("error") or "less than 99 % of the planned load was sent"
    save(case, n, r)
    if r.get("void"): raise SystemExit("VOID " + r["void"])
    if not led["ok"]: raise SystemExit("ledger violated")

def save(case, n, r):
    os.makedirs(OUT, exist_ok=True); p = f"{OUT}/{case}-{n}{'-void-%d' % time.time() if r.get('void') else ''}.json"; json.dump({"case": case, "run": n, **r}, open(p, "w"), ensure_ascii=False)
    log("done", case, n, {x: r[x] for x in ("seconds_to_ready", "done_s", "first_new_pod_s", "last_pod_left_s", "failed", "reclaiming") if x in r}, r["pass"])

if __name__ == "__main__":
    os.makedirs(OUT, exist_ok=True)
    if sys.argv[1] != "all": one(sys.argv[1], int(sys.argv[2])); sys.exit()
    for case, n in [("deploy", n) for n in (1, 2, 3)] + [(c, n) for n in (1, 2, 3) for c in ROUND] + [("reclaim", 4)]:
        if not os.path.exists(f"{OUT}/{case}-{n}.json"): one(case, n)
    rate(0); account_ok()
