#!/usr/bin/env python3
"""Measurements of plan C (CRITERIA.md section 10).
  fare.py sale    --arm 1|2|3|4|5 [--story a..g] [--fault NAME] --rep N     the sale, or the rumour of one
  fare.py reclaim --label C|K [--room] [--long] [--fault NAME] --rep N    normal load, Spot nodes taken away
Arms: 1 reactive only, 2 rumour levels, 3 rumour levels and waiting room, 4 the opening time is known (reference),
5 like 2, but "strong" already brings the Pods that the whole peak needs.
Results: measurements/fare/*.json, zone keys only, no account, network or instance ids. Needs scripts/lib.sh (lab_env)."""
import argparse, collections, concurrent.futures, datetime, json, os, sys, threading, time
from metrics import *
from usage import attach
from run import AZ, E, ROOT, acls, aws, guard, items, k, log, prices, prom, raw, ready, sh
from strike import instance_ids, quietly, strike
NF = json.loads(E["NODE_FIS"]); FIS = json.loads(E["FIS"]); NS = "fare"; NORMAL = 200
RUMOURS = json.load(open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "rumours.json")))
STORY = {  # opens: seconds after the rumoured time, None = never; feed; times the normal load
    "a": (0, "true", 10), "b": (-240, "true", 10), "c": (480, "true", 10), "d": (None, "true", 10), "e": (0, "none", 10), "f": (0, "true", 20), "g": (None, "inflated", 10)}
LEVEL_PODS = {"query": [0, 8, 15, 27], "book": [0, 2, 3, 4]}   # fewest Pods per zone: none, weak, strong, confirmed
LEVEL_PODS_5 = LEVEL_PODS | {"query": [0, 8, 26, 27]}
FAULTS = {  # seconds after the opening (sale) or after t0 (reclaim)
    "spotshort": None, "all-before": -300, "three": 60, "all": 60, "terminate": 60, "three+nocap": 60, "zone": 5, "three+guard": 60, "": None}

def each(f, xs):
    with concurrent.futures.ThreadPoolExecutor(8) as p: return list(p.map(f, xs))

# ---- talking to the lab ----
PODS = {}
def pod(app, zone=None):
    if (app, zone) not in PODS:
        sel = f"app={app}" + (f",client-zone={zone}" if zone else "")
        PODS[app, zone] = next(p["metadata"]["name"] for p in items("pods", "-n", NS, "-l", sel) if ready(p) and not p["metadata"].get("deletionTimestamp"))
    return PODS[app, zone]
def call(app, path, body=None, zone=None):
    a = ["kubectl", "--request-timeout=120s"] + (["create", "--raw"] if body is not None else ["get", "--raw"]) + [f"/api/v1/namespaces/{NS}/pods/{pod(app, zone)}:9100/proxy{path}"]
    return json.loads(sh(*a, *(["-f", "-"] if body is not None else []), inp=json.dumps(body) if body is not None else None, t=130))
def rate(segs, t):
    """The same reading of a plan as rateAt in app/load.go."""
    v = 0
    for s in segs:
        if t < s["at"]: break
        ramp = s.get("ramp", 0); v = v + (s["rps"] - v) * (t - s["at"]) / ramp if t < s["at"] + ramp else s["rps"]
    return v
KEY = sh("bash", "-c", "kubectl get secret gate -n fare -o jsonpath='{.data.control}' | base64 -d")
def plan(z, segs, long=0, gated=False): return call("load", "/plan", {"segments": segs, "long": long, "gated": gated}, z)
def result(z, a, b): return call("load", f"/result?from={int(a)}&to={int(b)}", zone=z)
def patch(kind, name, spec, ns=NS): k("patch", kind, name, *(["-n", ns] if ns else []), "--type=merge", "-p", json.dumps(spec))
def services(**spec):
    for s in ("query", "book"):
        for z in "abc": patch("zonalservice", f"{s}-{z}", {"spec": {q: (v[s] if isinstance(v, dict) and s in v else v) for q, v in spec.items()}})
def level_pods(want):
    """What the rumour levels ask for. Only a change restarts the rumour Pod, and every sale sets it, so no run inherits it from the one before."""
    now = next(e["value"] for e in json.loads(k("get", "deploy", "rumour", "-n", NS, "-o", "json"))["spec"]["template"]["spec"]["containers"][0]["env"] if e["name"] == "LEVEL_PODS")
    if json.loads(now) == want: return
    k("set", "env", "deploy/rumour", "-n", NS, "LEVEL_PODS=" + json.dumps(want)); sh("kubectl", "rollout", "status", "deploy/rumour", "-n", NS, "--timeout=180s", t=200); PODS.pop(("rumour", None), None); log("level pods", want)
def queue_delay(n=None):
    u = aws("sqs", "get-queue-url", "--queue-name", E["QUEUE"])["QueueUrl"]
    if n is not None: sh("aws", "sqs", "set-queue-attributes", "--region", E["AWS_REGION"], "--queue-url", u, "--attributes", f"DelaySeconds={n}")
    return int(aws("sqs", "get-queue-attributes", "--queue-url", u, "--attribute-names", "DelaySeconds")["Attributes"]["DelaySeconds"])
def nodes(pool="app"): return items("nodes", "-l", f"zonal.lab/pool={pool}")
def lab(n, key): return n["metadata"]["labels"].get(key)
def capacity(types):
    """What the pool may buy. A simulation of "none of that kind to be had": it shows the order Karpenter falls back in, not a real shortage."""
    p = json.loads(k("get", "nodepool", "app", "-o", "json")); r = p["spec"]["template"]["spec"]["requirements"]
    for x in r:
        if x["key"] == "karpenter.sh/capacity-type": x["values"] = types
    # nodes that no longer match would be replaced, so nothing may be disrupted meanwhile
    patch("nodepool", "app", {"spec": {"template": {"spec": {"requirements": r}}, "disruption": {"budgets": [{"nodes": "25%"}] if len(types) == 2 else [{"nodes": "0"}]}}}, None)

def freeze(on): patch("nodepool", "app", {"spec": {"disruption": {"budgets": [{"nodes": "0" if on else "25%"}]}}}, None)
def settle(want, limit=1500):
    """The same start for every run. Everything a fault can leave behind is checked, not assumed."""
    t0, since, told = time.time(), None, 0
    while time.time() - t0 < limit:
        t = time.time(); why = []
        try:
            o, np, N = each(lambda f: f(), (lambda: json.loads(k("get", "deploy,pdb", "-n", NS, "-o", "json"))["items"], lambda: json.loads(k("get", "nodepool", "app", "-o", "json")), nodes)); size = {x["metadata"]["name"]: x for x in o if x["kind"] == "Deployment"}
            for n, x in size.items():
                if x["metadata"].get("labels", {}).get("app") != "fare": continue
                r, up = x["spec"]["replicas"], x["status"].get("readyReplicas", 0); w = 0 if n.endswith("-temp") else want["size"][n[:-2]]
                if (r, up, x["status"].get("replicas", 0)) != (w, w, w): why.append(f"{n} {up}/{r}")
            if size["guard"]["status"].get("readyReplicas", 0) != want["guard"]: why.append("guard")
            for x in o:
                if x["kind"] == "PodDisruptionBudget" and (x["spec"].get("maxUnavailable") != "25%" or "zonal.lab/normal" in x["metadata"].get("annotations", {})): why.append("budget " + x["metadata"]["name"])
            if "zonal.lab/normal" in np["metadata"].get("annotations", {}): why.append("pool held")
            elif np["spec"]["disruption"]["budgets"] != [{"nodes": "0" if want["room"] else "25%"}]: freeze(want["room"]); why.append("pool budget")
            if sorted(next(x["values"] for x in np["spec"]["template"]["spec"]["requirements"] if x["key"] == "karpenter.sh/capacity-type")) != ["on-demand", "spot"]: why.append("pool capacity types")
            c = collections.Counter((AZ[lab(n, "topology.kubernetes.io/zone")], lab(n, "karpenter.sh/capacity-type"), ready(n) and not n["spec"].get("unschedulable") and not n["metadata"].get("deletionTimestamp")) for n in N)
            exp = {(z, "spot", True): 2 for z in "abc"} | ({(z, "on-demand", True): 1 for z in "abc"} if want["room"] else {})
            if c != exp: why.append("nodes " + " ".join(f"{z}:{q}{'' if up else '!'}={n}" for (z, q, up), n in sorted(c.items())))
            if want["quiet"]:
                for z, s in zip("abc", each(lambda z: result(z, t - 23, t - 3)["seconds"], "abc")):
                    if sum(failed(x) for q in ("query", "book") for x in s.get(q, [])) or len(s.get("query", [])) < 20: why.append(f"load {z}")
        except (RuntimeError, ValueError) as e: why.append("no answer: " + str(e)[-80:])   # the tunnel heals itself
        if not why: since = since or t
        else: since = None
        if since and t - since >= 20: log("settled after", round(t - t0), "s"); return
        if why and t - told >= 60: told = t; log("settling:", "; ".join(why)[:230])
        time.sleep(5)
    raise SystemExit("did not settle: " + "; ".join(why))

# ---- the rumour, told every ten seconds ----
def heard(feed, x, named):
    p = RUMOURS[feed]
    for (a, *u), (b, *v) in zip(p, p[1:]):
        if a <= x < b: au, me, sh_ = (q + (w - q) * (x - a) / (b - a) for q, w in zip(u, v)); break
    else: au, me, sh_ = 0, 0, 0
    return {"mentions": round(me), "authors": round(au), "times": {str(int(named)): round(au * sh_)} if sh_ else {}}
def tell(feed, clock, stop, levels):
    while not stop.is_set():
        t = time.time(); T = clock["T"] or t + 3000
        try:
            l = call("rumour", "/hear", heard(feed, t - T, T) | {"key": KEY})["level"]
            if not levels or levels[-1][1] != l: levels.append([t, l])
        except (RuntimeError, ValueError) as e: log("rumour:", str(e)[:80])
        stop.wait(max(0.5, 10 - (time.time() - t)))

# ---- faults ----
def experiment(template):
    i = aws("fis", "start-experiment", "--experiment-template-id", template, "--tags", f"Project={E['NAME']}")["experiment"]["id"]; log("experiment", i)
    try:
        for _ in range(60):
            x = aws("fis", "get-experiment", "--id", i)["experiment"]; a = next(iter(x["actions"].values()))
            if a["state"]["status"] in ("running", "completed") and a.get("startTime"): return i, datetime.datetime.fromisoformat(a["startTime"]).timestamp()   # the moment AWS acts, not the moment we asked
            if x["state"]["status"] in ("failed", "stopped", "cancelled"): raise SystemExit(f"experiment {x['state']}")
            time.sleep(0.5)
        raise RuntimeError("the experiment did not start in time")
    except BaseException: quietly("fis", "stop-experiment", "--id", i); raise   # it may have begun although nobody could see it
def choose(per_zone, spot=True):
    """The nodes to hit, their instance ids and how many Pods run there. per_zone None = all. Takes the ones with most Pods first: the worst case."""
    on = collections.Counter(p["spec"].get("nodeName") for p in items("pods", "-n", NS, "-l", "app=fare")); got = []
    for z in "abc":
        c = sorted((n for n in nodes() if AZ[lab(n, "topology.kubernetes.io/zone")] == z and ready(n) and not n["metadata"].get("deletionTimestamp") and (not spot or lab(n, "karpenter.sh/capacity-type") == "spot")), key=lambda n: -on[n["metadata"]["name"]])
        got += c[:per_zone]
    if not got: raise SystemExit("no node to hit")
    return [n["metadata"]["name"] for n in got], instance_ids(got), sum(on[n["metadata"]["name"]] for n in got)
def mass_reclaim_ok(fault):
    """All Spot nodes at once can use up the EC2 call limits of the whole account, so somebody has to agree first."""
    return fault not in ("all", "all-before") or os.environ.get("MASS_RECLAIM") == "approved"
def inject(name, zone, rec):
    """Runs in its own thread at the right moment."""
    ids = []
    try:
        if not mass_reclaim_ok(name): raise PermissionError(f"{name} needs MASS_RECLAIM=approved from the owner of the account")   # also for callers that are not the command below
        if name in ("three", "three+nocap", "three+guard", "terminate"): rec["nodes"], ids, rec["pods_on_them"] = choose(1, name != "terminate")
        if name in ("all", "all-before"): rec["nodes"], ids, rec["pods_on_them"] = choose(None)
        if name == "three+nocap": rec["ice"] = experiment(NF["no_capacity_anywhere"])
        if rec.get("nodes"): rec["asked_at"] = time.time(); rec["id"], rec["at"] = strike(NF["terminate" if name == "terminate" else "reclaim"], ids, experiment)
        if name == "three+guard": time.sleep(6); k("scale", "deploy", "guard", "-n", NS, "--replicas=0"); rec["guard_off_at"] = time.time()
        if name == "three+leader": time.sleep(6); h = json.loads(k("get", "lease", "guard", "-n", NS, "-o", "json"))["spec"]["holderIdentity"]; k("delete", "pod", h, "-n", NS, "--grace-period=0", "--force"); rec["leader_killed_at"] = time.time()
        if name == "zone": rec["id"], rec["at"] = experiment(FIS["zone_down"][zone])
        if name == "crash":
            rec["at"] = time.time(); rec["pods"] = 0
            for z in "abc":
                p = next(p["metadata"]["name"] for p in items("pods", "-n", NS, "-l", f"app=fare,svc=book,role=main,zone-key={z}") if ready(p)); raw(f"/api/v1/namespaces/{NS}/pods/{p}:9100/proxy/crash", {"key": KEY}); rec["pods"] += 1
        log("fault", name, "on", len(rec.get("nodes", [])), "nodes")
    except BaseException as e:
        rec["error"] = repr(e)[:300]; log("FAULT FAILED", rec["error"])
        if rec.get("ice"): quietly("fis", "stop-experiment", "--id", rec["ice"][0])

# ---- reading the diary ----
def tidy(diary):
    """In order of time. A node registers before all its labels are there, so what an early line lacks comes from a later one."""
    d, known = sorted(diary, key=lambda e: e["t"]), collections.defaultdict(dict)
    for e in d:
        if e["k"] == "node": known[e["n"]].update({q: e[q] for q in "cizr" if e.get(q)})
    return [known[e["n"]] | e if e["k"] == "node" else e for e in d]
def story_of(diary, t0, t1, notice=None, hit=()):
    """Ready Pods per service and zone over time, node minutes and cost, and what happened to the Pods on the nodes that were hit."""
    where, alive, pods, series, od, big = {}, {}, {}, collections.defaultdict(list), [], []
    up = collections.Counter(); spotted = {}; terms, temps = [], {}
    machines, lost = [], set()   # a new node can get the name (private IP) of one that is gone
    for e in tidy(diary):
        n = e["n"]
        if e["k"] == "node" and e.get("r") == "app":
            if e["w"] == "new": alive[n] = dict(e, end=None); machines.append(alive[n])
            if e["w"] == "ready" and n in alive: alive[n].setdefault("up", e["t"])
            if e["w"] == "gone" and n in alive: alive[n]["end"] = e["t"]
            if e["w"] == "gone" and notice and e["t"] >= notice: lost.add(n)
        if e["k"] == "pod":
            p = pods.setdefault(n, {"new": e["t"], "s": f"{e.get('s')}-{e.get('z')}", "r": e.get("r"), "up": False})
            if e["w"] == "bound": p["node"] = e["o"]; p["hit"] = e["o"] in hit and e["o"] not in lost
            was = p["up"]
            if e["w"] == "ready": p["up"] = True; p.setdefault("ready", e["t"])
            if e["w"] in ("unready", "term", "gone"): p["up"] = False
            if e["w"] == "term" or (e["w"] == "gone" and "term" not in p):
                p["term"] = e["t"]
                if p.get("hit") and e["t"] >= notice - 1: terms.append(e["t"])
            if p["up"] != was: up[p["s"]] += 1 if p["up"] else -1; series[p["s"]].append([round(e["t"] - t0, 1), up[p["s"]]])
    P = prices({x["i"] for x in machines}); usd = collections.Counter()
    for x in machines:
        h = max(0, min(x["end"] or t1, t1) - max(x["t"], t0)) / 3600; z = AZ[x["z"]]
        usd["usd"] += h * (P[x["i"]]["on-demand"] if x["c"] == "on-demand" else P[x["i"]]["spot"].get(z, 0)); usd[x["c"] + "_node_min"] += h * 60
    low = {}
    for s, v in series.items():
        before = [n for t, n in v if t <= 0]; last = [b[0] - a[0] for a, b in zip(v, v[1:])] + [9]
        low[s] = min([n for (t, n), d in zip(v, last) if 0 < t <= t1 - t0 and d >= 1] + before[-1:])   # deletion times are whole seconds, so shorter values may only be a swapped order
    out = {"cost": {q: round(v, 4) for q, v in usd.items()}, "min_ready": low, "ready": {s: [x for x in v if x[0] > -900] for s, v in series.items()},
           "nodes": sorted(([round(x["t"] - t0), round(x["up"] - x["t"]) if "up" in x else None, round(x["end"] - t0) if x["end"] else None, x["c"], x["i"], AZ[x["z"]]] for x in machines), key=lambda v: v[0])}
    odn = [x for x in machines if x["c"] == "on-demand"]; out["on_demand_nodes"] = len([x for x in odn if (x["end"] or t1) > t0]); out["on_demand_gone_s"] = None if any(x["end"] is None for x in odn) else round(max([x["end"] - t0 for x in odn] or [0]))
    if notice:
        T = [p for p in pods.values() if p["r"] == "temp" and p["new"] >= notice - 1]
        out["move"] = {"last_sigterm_s": round(max(terms) - notice + 10, 1) if terms else None, "first_sigterm_s": round(min(terms) - notice + 10, 1) if terms else None, "pods_hit": len(terms), "temp_pods": len(T),
                       "temp_ready_s": sorted(round(p["ready"] - notice, 1) for p in T if "ready" in p), "temp_on": dict(collections.Counter(alive.get(p.get("node"), {}).get("c", "none") for p in T))}
    return out

def numbers(per, zones, t0, D, kind):
    bounds = per[zones[0]]["bounds"]; s = merge([per[z]["seconds"].get(kind, []) for z in zones]); cut = lambda a, b, q=s: [x for x in q if t0 + a <= x["t"] < t0 + b]; w = cut(0, D)
    by = {z: [x for x in per[z]["seconds"].get(kind, []) if t0 <= x["t"] < t0 + D] for z in zones}
    return {"sent": sum(x["sent"] for x in w), "failed": sum(map(failed, w)), "fail_pct": fail_pct(w), "fail_pct_first_120s": fail_pct(cut(0, 120)), "p50_ms": quantile(w, bounds, .5), "p99_ms": quantile(w, bounds), "recovery_s": recovery(s, bounds, t0, end=D),
            "codes": dict(sum((collections.Counter(x["codes"]) for x in w), collections.Counter())), "by_client": {z: {"sent": sum(x["sent"] for x in v), "failed": sum(map(failed, v))} for z, v in by.items()},
            "same_zone_pct": round(sum(shares(v)["zone"].get(az, 0) for az, z in AZ.items() for v in [by.get(z, [])] if v and shares(v)) / len(zones), 1),
            "per_10s": [[x, fail_pct(cut(x, x + 10)), quantile(cut(x, x + 10), bounds), round(sum(q["sent"] for q in cut(x, x + 10)) / 10)] for x in range(-60, D, 10)]}

def check(epoch, zones):
    """Wait for the reconciliation, then compare everything with the ledger. Any violation stops the whole campaign."""
    bad = ("lost", "flipped", "oversold_flights", "stock_mismatch_flights"); after = f"{int(time.time())}"
    def one(z):
        call("load", "/epoch", {"id": after, "sale": 6, "regular": 20, "seats": 400}, z)   # new bookings go elsewhere, so this set can come to an end
        for _ in range(40):
            v = call("load", f"/verify?epoch={epoch}", zone=z); c = v["counts"]
            if not c["unresolved"] and not c["still_open"]: break
            time.sleep(5)
        return v
    out = dict(zip(zones, each(one, zones)))
    tot = collections.Counter()
    for v in out.values(): tot.update(v["counts"])
    r = {"bookings": dict(tot), "resolve_s": {z: v.get("resolve_s") for z, v in out.items() if v.get("resolve_s")}, "ok": not any(tot[b] for b in bad + ("unresolved", "still_open"))}
    if not r["ok"]: r["examples"] = {z: v["examples"] for z, v in out.items()}
    return r

def keep(diary):
    """The raw diary has node names, so it stays in the work folder, outside the repository."""
    d = f"{E['WORK']}/diaries"; os.makedirs(d, exist_ok=True); json.dump(diary, open(f"{d}/{int(time.time())}.json", "w")); return diary
def save(name, out):
    d = f"{ROOT}/measurements/fare"; os.makedirs(d, exist_ok=True); json.dump(out, open(f"{d}/{name}.json", "w"), separators=(",", ":"))
    brief = {q: out.get(q) for q in ("extra_usd", "on_demand_gone_s", "move", "waiting_room", "load_ok") if out.get(q) is not None}
    log("done", name, {q: {i: out[q][i] for i in ("fail_pct", "fail_pct_first_120s", "recovery_s", "p99_ms", "codes")} for q in ("query", "book")}, brief, "LEDGER", "ok" if out["ledger"]["ok"] else "VIOLATED", out["ledger"]["bookings"])
    if not out["ledger"]["ok"]: sys.exit(3)

def sale(a):
    opens, feed, times = STORY[a.story]; heed = a.arm in (2, 3, 5); gated = a.arm == 3; long_way = heed or a.story == "g"
    services(signals={"rumour": int(heed), "gate": int(gated)}, cron={"start": "0 0 29 2 *", "end": "1 0 29 2 *", "replicas": "1"}); queue_delay(a.delay); k("scale", "deploy", "guard", "-n", NS, "--replicas=2"); k("scale", "deploy", "room", "-n", NS, "--replicas=0")
    level_pods(LEVEL_PODS_5 if a.arm == 5 else LEVEL_PODS); call("rumour", "/reset", {"key": KEY}); epoch = f"{int(time.time())}"
    for z in "abc": call("load", "/epoch", {"id": epoch, "sale": a.flights // 3, "regular": 20, "seats": 400}, z); plan(z, [{"at": time.time(), "rps": NORMAL}], gated=gated)
    clock, stop, levels = {"T": None}, threading.Event(), []; threading.Thread(target=tell, args=(feed, clock, stop, levels), daemon=True).start()
    log("sale", vars(a), "settling"); settle({"size": {"query": 3, "book": 2}, "guard": 2, "room": False, "quiet": True}); call("recorder", "/diary/new", {"key": KEY})
    ahead = 520 if long_way else a.lead + 60 if a.arm == 4 else 200; begin = time.time() + 1
    T = clock["T"] = (int(time.time() + ahead) // 60 + 1) * 60; O = T + (opens or 0); real = opens is not None; D = 900; begin = max(begin, T - 480)
    if a.arm == 4:
        c = lambda t: time.strftime("%-M %-H %-d %-m *", time.gmtime(t)); cr = lambda n: {"start": c(T - a.lead), "end": c(T + 300), "replicas": str(n)}
        services(cron={"query": cr(27), "book": cr(4)})
    top = NORMAL * times; plans = {}
    segs = [{"at": time.time() - 1, "rps": NORMAL}, {"at": O - 120, "rps": 2 * NORMAL, "ramp": 120}] + ([{"at": O, "rps": top, "ramp": 10}, {"at": O + 300, "rps": NORMAL, "ramp": 600}] if real else [{"at": O + 300, "rps": NORMAL, "ramp": 60}])
    for z in "abc":
        plan(z, segs, gated=gated); plans[z] = segs
        if real: call("load", "/sale", {"at": O}, z)
    log("rumoured for", time.strftime("%H:%M:%S", time.gmtime(T)), "opens", time.strftime("%H:%M:%S", time.gmtime(O)) if real else "never")
    f, before, gs = {}, None, threading.Event(); surv = "abc"
    if a.fault == "spotshort": time.sleep(max(0, T - 500 - time.time())); capacity(["on-demand"]); f["spot_off_at"] = time.time()
    elif a.fault:
        if a.fault == "zone": before = acls()
        time.sleep(max(0, O + FAULTS[a.fault] - (3 if a.fault != "zone" else 0) - time.time()))
        if a.fault == "zone":
            threading.Thread(target=guard, args=(before, gs), daemon=True).start(); surv = "abc".replace(a.zone, "")
            for z in surv: plans[z] = segs[:2] + [{"at": O, "rps": top, "ramp": 10}, {"at": O + 65, "rps": top * 1.5}, {"at": O + 300, "rps": NORMAL * 1.5, "ramp": 600}]; plan(z, plans[z], gated=gated)
        inject(a.fault, a.zone, f)
    if a.fault == "spotshort": time.sleep(max(0, O + 300 - time.time())); capacity(["spot", "on-demand"]); f["spot_on_at"] = time.time()
    time.sleep(max(0, O + D + 5 - time.time()))
    for z in surv: plan(z, [{"at": time.time(), "rps": NORMAL}], gated=gated)
    if a.fault == "three+guard": k("scale", "deploy", "guard", "-n", NS, "--replicas=2")
    if a.fault == "zone":
        gs.set()
        for _ in range(60):
            try: result(a.zone, O, O + 1); break
            except RuntimeError: time.sleep(5)
        plan(a.zone, [{"at": time.time(), "rps": NORMAL}], gated=gated); f["foreign_acls_unchanged"] = acls() == before
    per = {z: result(z, O - 60, O + D) for z in "abc"}; waits = {z: call("load", f"/waits?from={int(O)}&to={int(O + D)}", zone=z) for z in "abc"} if gated else None
    end = time.time() + a.tail   # how long the extra nodes stay is part of the price
    while time.time() < end:
        n = nodes(); r = {x["metadata"]["name"]: x["spec"]["replicas"] for x in items("deploy", "-n", NS, "-l", "app=fare")}
        if len(n) <= 6 and all(lab(x, "karpenter.sh/capacity-type") == "spot" for x in n) and all(r[f"query-{z}"] == 3 for z in "abc"): break
        time.sleep(10)
    t1 = time.time(); stop.set(); diary = keep(call("recorder", "/diary")); led = check(epoch, "abc")
    s = story_of(diary, begin, t1, f.get("at"), set(f.get("nodes", []))); r60 = normal_rate(diary, begin)
    planned = sum(rate(plans[z], t + 0.5) for z in surv for t in range(int(O), int(O) + D)); sent = sum(x["sent"] for z in surv for q in ("query", "book") for x in per[z]["seconds"][q] if O <= x["t"] < O + D)
    out = {"scenario": "sale", "arm": a.arm, "level_pods": (LEVEL_PODS_5 if a.arm == 5 else LEVEL_PODS) if heed else None, "story": a.story, "fault": a.fault, "rep": a.rep, "note": a.note, "utc": time.strftime("%Y-%m-%dT%H:%MZ", time.gmtime(O)), "queue_delay_s": a.delay, "lead_s": a.lead if a.arm == 4 else None, "peak_rps": 3 * top if real else None,
           "times_from": "opening (named time if it never opens); cost, nodes and ready from 8 min before the named time", "opens_after_named_s": opens, "query": numbers(per, surv, O, D, "query"), "book": numbers(per, surv, O, D, "book"), "waiting_room": waits, "levels": [[round(t - T), l] for t, l in levels],
           "injection": {q: (round(v - O, 1) if q == "at" or q.endswith("_at") else len(v) if q == "nodes" else v) for q, v in f.items() if q not in ("id", "ice")}, "sent_of_plan_pct": round(100 * sent / planned, 2), "load_ok": sent >= 0.99 * planned, "back_to_normal_s": round(t1 - O), "extra_usd": round(s["cost"]["usd"] - r60 * (t1 - begin) / 3600, 4), "normal_usd_per_h": round(r60, 4), "ledger": led, **s}
    if a.fault == "zone": out["dark_zone_client"] = {q: numbers(per, a.zone, O, 65, q)["fail_pct"] for q in ("query", "book")}
    out["replicas_series"] = [[round(e["t"] - O, 1), e["n"], e.get("v", 0)] for e in diary if e["k"] == "deploy" and e["t"] > O - 900]
    if f.get("error"): out["void"] = f["error"]
    attach(out, NS, O - 60, O + D)
    save(f"sale-arm{a.arm}-{a.story}{'-' + a.fault if a.fault else ''}{'-' + a.tag if a.tag else ''}-{a.rep}", out)
    if f.get("error") or not out["load_ok"]: raise SystemExit("VOID " + str(f.get("error") or f"only {out['sent_of_plan_pct']} % of the planned load was sent"))

def normal_rate(diary, t):
    """USD per hour of the application nodes that exist at t."""
    n = {}
    for e in tidy(diary):
        if e["k"] == "node" and e["t"] <= t + 1:
            if e["w"] == "new" and e.get("r") == "app": n[e["n"]] = e
            if e["w"] == "gone": n.pop(e["n"], None)
    P = prices({x["i"] for x in n.values()}); return sum(P[x["i"]]["on-demand"] if x["c"] == "on-demand" else P[x["i"]]["spot"].get(AZ[x["z"]], 0) for x in n.values())

def reclaim(a):
    C = a.label != "K"; on = 2 if C and a.fault != "guard-off" else 0
    services(signals={"rumour": 0, "gate": 0}, cron={"start": "0 0 29 2 *", "end": "1 0 29 2 *", "replicas": "1"}, tempPrefers=["on-demand", "spot"] if a.anywhere else ["on-demand"]); queue_delay(a.delay if C else 0); k("scale", "deploy", "guard", "-n", NS, f"--replicas={on}")
    k("scale", "deploy", "room", "-n", NS, "--replicas=0"); epoch = f"{int(time.time())}"
    for z in "abc": call("load", "/epoch", {"id": epoch, "sale": 6, "regular": 20, "seats": 400}, z); plan(z, [{"at": time.time(), "rps": NORMAL}], long=1 if a.long else 0)
    log("reclaim", vars(a), "settling"); want = {"size": {"query": 3, "book": 2}, "guard": on, "room": False, "quiet": True}; settle(want)
    if a.room: freeze(True); k("scale", "deploy", "room", "-n", NS, "--replicas=3"); settle(want | {"room": True})
    call("recorder", "/diary/new", {"key": KEY})
    if a.long: time.sleep(max(0, 55 - (time.time() - int(epoch))))
    f = {}; name = {"": "three", "guard-off": "three", "zone": "three", "normal": None}.get(a.fault, a.fault); before = acls() if a.fault == "zone" else None; gs = threading.Event()
    if a.fault == "zone": threading.Thread(target=guard, args=(before, gs), daemon=True).start(); f["zone_id"], f["zone_at"] = experiment(FIS["zone_down"][a.zone])
    if a.fault == "spot-off": capacity(["on-demand"]); name = "three"
    if a.fault == "od-off": capacity(["spot"]); name = "three"
    t0 = time.time(); surv = "abc".replace(a.zone, "") if a.fault == "zone" else "abc"
    if a.fault == "zone":
        for z in surv: plan(z, [{"at": t0, "rps": NORMAL}, {"at": t0 + 60, "rps": NORMAL * 1.5}])
    if name: inject(name, a.zone, f)
    t0 = f.get("at", t0); D = 300; time.sleep(max(0, t0 + D + (70 if a.long else 5) - time.time())); gs.set()
    if a.fault in ("spot-off", "od-off"): capacity(["spot", "on-demand"])
    if a.fault == "three+guard": k("scale", "deploy", "guard", "-n", NS, "--replicas=2")
    if a.fault == "zone":
        for _ in range(60):
            try: result(a.zone, t0, t0 + 1); break
            except RuntimeError: time.sleep(5)
        f["foreign_acls_unchanged"] = acls() == before
        for z in "abc": plan(z, [{"at": time.time(), "rps": NORMAL}])
    per = {z: result(z, t0 - 60, t0 + D + 1) for z in "abc"}; diary = keep(call("recorder", "/diary")); led = check(epoch, "abc"); s = story_of(diary, t0, t0 + D, f.get("at"), set(f.get("nodes", [])))
    # long requests that were under way or began within the two minutes of the notice
    l = [x for z in surv for x in per[z]["seconds"].get("long", []) if t0 - 50 <= x["t"] < t0 + 125]
    sent = sum(x["sent"] for z in surv for q in ("query", "book") for x in per[z]["seconds"][q] if t0 <= x["t"] < t0 + D)
    out = {"scenario": "reclaim", "label": a.label, "fault": a.fault, "rep": a.rep, "room": a.room, "queue_delay_s": a.delay if C else 0, "temp_prefers": "none" if a.anywhere else "on-demand", "note": a.note, "utc": time.strftime("%Y-%m-%dT%H:%MZ", time.gmtime(t0)), "query": numbers(per, surv, t0, D, "query"), "book": numbers(per, surv, t0, D, "book"),
           "long": {"sent": sum(x["sent"] for x in l), "cut": sum(map(failed, l)), "codes": dict(sum((collections.Counter(x["codes"]) for x in l), collections.Counter()))} if a.long else None,
           "injection": {q: (round(v - t0, 1) if q == "at" or q.endswith("_at") else len(v) if q == "nodes" else v) for q, v in f.items() if q not in ("id", "ice", "zone_id")}, "load_ok": sent > 0, "ledger": led, **s}
    if f.get("error"): out["void"] = f["error"]
    k("scale", "deploy", "room", "-n", NS, "--replicas=0")
    attach(out, NS, t0 - 60, t0 + D)
    save(f"{a.label}-{a.fault or 'three'}{'-room' if a.room else ''}{'-long' if a.long else ''}{'-anywhere' if a.anywhere else ''}{'-delay%d' % a.delay if a.delay != 60 and C else ''}{'-' + a.tag if a.tag else ''}-{a.rep}", out)
    if f.get("error"): raise SystemExit("VOID " + f["error"])

if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter); s = p.add_subparsers(required=True)
    for n, fn in (("sale", sale), ("reclaim", reclaim)):
        q = s.add_parser(n); q.set_defaults(fn=fn); q.add_argument("--rep", type=int, default=1); q.add_argument("--fault", default=""); q.add_argument("--zone", default="a"); q.add_argument("--delay", type=int, default=60, help="seconds that Karpenter's queue is late"); q.add_argument("--note", default=""); q.add_argument("--tag", default="")
        if n == "sale": q.add_argument("--arm", type=int, required=True); q.add_argument("--story", default="a", choices=list(STORY)); q.add_argument("--lead", type=int, default=420); q.add_argument("--flights", type=int, default=100); q.add_argument("--tail", type=int, default=1200)
        else: q.add_argument("--label", default="C"); q.add_argument("--room", action="store_true"); q.add_argument("--long", action="store_true"); q.add_argument("--anywhere", action="store_true", help="temporary Pods have no preference for On-Demand")
    a = p.parse_args(); f = a.fn; del a.fn
    if not mass_reclaim_ok(a.fault): sys.exit("this replaces every Spot node of the application at once, which can use up the EC2 call limits of the whole account: set MASS_RECLAIM=approved only when the owner of the account agrees")
    f(a)
