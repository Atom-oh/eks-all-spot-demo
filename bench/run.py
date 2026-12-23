#!/usr/bin/env python3
"""One measurement on the running lab.
usage: run.py <scenario> --label A --rep 1 [--zone a] [--delay 60] [--signals inflight,istio,external] [--lead 60]
scenarios: normal | surge | zone | reclaim | reclaimall | nocap | spotshort | falsealarm
--set base.replicas=9,targetInflight=5 changes the WebApp for this run; --idle-spot and --idle-nodes say what one zone looks like at rest with it; --duration 1800 for the long runs
Results: measurements/eks/<label>-<scenario>-...json with zone keys a, b, c; no account, network or instance ids.
Needs the environment of scripts/lib.sh (use scripts/05-measure.sh)."""
import argparse, collections, concurrent.futures, json, os, statistics, subprocess, sys, threading, time, urllib.parse
from metrics import *
E = os.environ; ROOT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..")
NORMAL, PEAK, RAMP = 200, 800, 60
AZ = {E["ZONE_" + z.upper()]: z for z in "abc"}; FIS = json.loads(E["FIS"])

def sh(*a, inp=None, check=True, t=30):
    for i in range(6):
        try: r = subprocess.run(a, input=inp, capture_output=True, text=True, timeout=t)
        except subprocess.TimeoutExpired: r = None
        if r and r.returncode == 0: return r.stdout
        if not check: return ""
        time.sleep(1 + i)
    raise RuntimeError(f"{a[:6]}: {r.stderr[:300] if r else 'timeout'}")
k = lambda *a, **q: sh("kubectl", "--request-timeout=10s", *a, **q)
aws = lambda *a: json.loads(sh("aws", *a, "--region", E["AWS_REGION"], "--output", "json") or "{}")
items = lambda *a: json.loads(k("get", *a, "-o", "json"))["items"]
def raw(path, body=None): return json.loads(k("create", "--raw", path, "-f", "-", inp=json.dumps(body)) if body is not None else k("get", "--raw", path))
def ready(o, kind="Ready"): return any(c["type"] == kind and c["status"] == "True" for c in o.get("status", {}).get("conditions", []))
def log(*a): print(time.strftime("%H:%M:%S", time.gmtime()), *a, flush=True)

LOAD = {}
def find_load():
    LOAD.update({p["metadata"]["labels"]["client-zone"]: p["metadata"]["name"] for p in items("pods", "-n", "web", "-l", "app=load") if ready(p)})
def plan(z, segs): return raw(f"/api/v1/namespaces/web/pods/{LOAD[z]}:9100/proxy/plan", segs)
def result(z, a, b): return raw(f"/api/v1/namespaces/web/pods/{LOAD[z]}:9100/proxy/result?from={int(a)}&to={int(b)}")
def prom(q, a=None, b=None, step=5):
    for p in [x["metadata"]["name"] for x in items("pods", "-n", "monitoring", "-l", "app=prometheus") if ready(x)]:
        try:
            u = f"/api/v1/namespaces/monitoring/pods/{p}:9090/proxy/api/v1/" + (f"query_range?query={urllib.parse.quote(q)}&start={a}&end={b}&step={step}" if a else f"query?query={urllib.parse.quote(q)}")
            return raw(u)["data"]["result"]
        except (RuntimeError, ValueError): continue
    return []

# ---- recorder: what the cluster looked like, every 2 s; only changes are kept ----
class Recorder(threading.Thread):
    def __init__(s): super().__init__(daemon=True); s.on, s.log, s.nodes, s.last = True, [], {}, None
    def snap(s):
        o = json.loads(k("get", "deploy,rollout,hpa,webapp", "-n", "web", "-o", "json", check=False) or '{"items":[]}')["items"]
        r = {"desired": {}, "ready": {}, "hpa": {}, "min": {}, "boost": {}}
        for x in o:
            n, kind, st = x["metadata"]["name"], x["kind"], x.get("status", {})
            if kind == "Deployment" and n.startswith("web-spot-"): r["desired"][n[-1]] = x["spec"].get("replicas"); r["ready"][n[-1]] = st.get("readyReplicas", 0)
            if kind == "Rollout": r["ready"]["base"] = st.get("readyReplicas", 0)
            if kind == "HorizontalPodAutoscaler": z = n[-1]; r["hpa"][z] = st.get("desiredReplicas"); r["min"][z] = x["spec"].get("minReplicas")
            if kind == "WebApp": r["boost"] = x["spec"].get("boost", {})
        c = collections.Counter()
        for n in json.loads(k("get", "nodes", "-o", "json", check=False) or '{"items":[]}')["items"]:
            l = n["metadata"]["labels"]; pool = l.get("zonal.lab/pool", "?"); cap = l.get("karpenter.sh/capacity-type", "on-demand"); z = AZ.get(l.get("topology.kubernetes.io/zone"), "?")
            c[f"{pool}/{cap}/{z}/{'ready' if ready(n) else 'notready'}"] += 1
            u = s.nodes.setdefault(n["metadata"]["name"], {"pool": pool, "cap": cap, "zone": z, "type": l["node.kubernetes.io/instance-type"], "first": time.time()}); u["last"] = time.time()
        r["nodes"] = dict(sorted(c.items())); return r
    def run(s):
        while s.on:
            t = time.time()
            try: v = s.snap()
            except Exception as e: v = None; print("recorder:", str(e)[:120], file=sys.stderr)
            if v and v["ready"] and v != s.last: s.log.append([round(t, 1), v]); s.last = v
            time.sleep(max(0.1, 2 - (time.time() - t)))

def prices(types):
    p = json.load(open(f"{E['WORK']}/prices.json")) if os.path.exists(f"{E['WORK']}/prices.json") else {}
    for t in types:
        if t in p: continue
        od = json.loads(sh("aws", "pricing", "get-products", "--region", "us-east-1", "--service-code", "AmazonEC2", "--output", "json", "--filters", *[f"Type=TERM_MATCH,Field={f},Value={v}" for f, v in
             (("instanceType", t), ("regionCode", E["AWS_REGION"]), ("operatingSystem", "Linux"), ("tenancy", "Shared"), ("preInstalledSw", "NA"), ("capacitystatus", "Used"))]))["PriceList"]
        d = json.loads(od[0])["terms"]["OnDemand"]; usd = float(next(iter(next(iter(d.values()))["priceDimensions"].values()))["pricePerUnit"]["USD"])
        h = aws("ec2", "describe-spot-price-history", "--instance-types", t, "--product-descriptions", "Linux/UNIX", "--start-time", time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()))["SpotPriceHistory"]
        p[t] = {"on-demand": usd, "spot": {AZ[x["AvailabilityZone"]]: float(x["SpotPrice"]) for x in h if x["AvailabilityZone"] in AZ}}
        json.dump(p, open(f"{E['WORK']}/prices.json", "w"))
    return p
def cost(nodes, a, b):
    p, out = prices({n["type"] for n in nodes.values()}), collections.Counter()
    for n in nodes.values():
        h = max(0, min(n["last"], b) - max(n["first"], a)) / 3600
        if n["pool"] != "system": out["usd"] += h * (p[n["type"]]["on-demand"] if n["cap"] == "on-demand" else p[n["type"]]["spot"].get(n["zone"], 0)); out[n["cap"] + "_node_min"] += h * 60
    return {q: round(v, 5) for q, v in out.items()}

# ---- guard: while a zone is cut, network ACLs of subnets that are not ours must not move ----
def acls():
    vpc = aws("ec2", "describe-subnets", "--subnet-ids", E["SUBNET_A"])["Subnets"][0]["VpcId"]; mine = {E["SUBNET_" + z] for z in "ABC"}
    return {x["SubnetId"]: x["NetworkAclId"] for n in aws("ec2", "describe-network-acls", "--filters", f"Name=vpc-id,Values={vpc}")["NetworkAcls"] for x in n["Associations"] if x["SubnetId"] not in mine}
def guard(before, stop):
    while not stop.is_set():
        if acls() != before: sh("aws", "cloudwatch", "put-metric-data", "--region", E["AWS_REGION"], "--namespace", E["NAME"], "--metric-name", "Abort", "--value", "1"); log("ABORT: a foreign subnet changed"); return
        stop.wait(10)

def fis(template):
    i = aws("fis", "start-experiment", "--experiment-template-id", template, "--tags", f"Project={E['NAME']}")["experiment"]["id"]
    for _ in range(60):
        x = aws("fis", "get-experiment", "--id", i)["experiment"]; a = next(iter(x["actions"].values()))
        if a["state"]["status"] in ("running", "completed"): return i, time.time()
        if x["state"]["status"] in ("failed", "stopped", "cancelled"): raise SystemExit(f"experiment {x['state']}")
        time.sleep(1)

def instance(**spec): k("apply", "--server-side", "--force-conflicts", "--field-manager=bench", "-f", "-", inp=json.dumps({"apiVersion": "demo.lab/v1alpha1", "kind": "WebApp", "metadata": {"name": "web", "namespace": "web"}, "spec": spec}))

def keda():
    """zone -> operator Pod, and the zone of the leader. A leader inside a cut zone stops scaling, so runs are only comparable with the leader in the same place."""
    n = {x["metadata"]["name"]: AZ.get(x["metadata"]["labels"].get("topology.kubernetes.io/zone")) for x in items("nodes")}
    pods = {x["metadata"]["name"]: n.get(x["spec"].get("nodeName")) for x in items("pods", "-n", "keda", "-l", "app=keda-operator") if ready(x) and not x["metadata"].get("deletionTimestamp")}
    h = json.loads(k("get", "lease", "operator.keda.sh", "-n", "keda", "-o", "json"))["spec"].get("holderIdentity", "")
    return {z: q for q, z in pods.items()}, next((z for q, z in pods.items() if h.startswith(q)), None)
def place_leader(want, zones="bc"):
    """Replace operator Pods until there is one in each of these zones and the leader is in the wanted one."""
    other = next(z for z in "abc" if z not in zones); node = next(x["metadata"]["name"] for x in items("nodes", "-l", "zonal.lab/pool=system") if AZ.get(x["metadata"]["labels"]["topology.kubernetes.io/zone"]) == other)
    k("cordon", node)
    try:
        for _ in range(40):
            pods, lead = keda()
            if set(pods) == set(zones) and lead == want: return
            if other in pods: k("delete", "pod", "-n", "keda", pods[other])
            elif set(pods) == set(zones) and lead: k("delete", "pod", "-n", "keda", pods[lead])
            time.sleep(10)
        raise SystemExit(f"KEDA leader is in {lead}, not in {want}")
    finally: k("uncordon", node)

def settle(limit=1500, base=6, spot=1, nodes=1):
    """Same start for every run: normal load, every node Ready, one Spot node per zone and no spare one, no boost, 60 s without failures and without a replica change."""
    now = time.time(); [plan(z, [{"at": now, "rps": NORMAL}]) for z in "abc"]; since, prev = None, None
    while time.time() - now < limit:
        r = Recorder().snap(); t = time.time(); calm = [s for z in "abc" for s in result(z, t - 33, t - 3)["seconds"]]
        ok = ({n: c for n, c in r["nodes"].items() if "notready" in n or n.startswith("surge")} == {f"surge/spot/{z}/ready": nodes for z in "abc"} and not any(r["boost"].values()) and r["ready"].get("base") == base and r["ready"] == {**r["desired"], "base": base}
              and len(calm) >= 85 and sum(map(failed, calm)) == 0 and set(r["desired"].values()) == {spot})
        key = json.dumps([r["desired"], r["nodes"]])
        since = (since if since and key == prev else t) if ok else None; prev = key
        if since and t - since >= 60: return r
        time.sleep(5)
    raise SystemExit(f"did not settle: {r}")

def main():
    p = argparse.ArgumentParser(); p.add_argument("scenario"); p.add_argument("--label", required=True); p.add_argument("--rep", type=int, default=1); p.add_argument("--zone", default="a")
    p.add_argument("--delay", type=int, default=60); p.add_argument("--signals", default="inflight"); p.add_argument("--lead", type=int, default=60); p.add_argument("--note", default=""); p.add_argument("--leader"); p.add_argument("--set", default=""); p.add_argument("--idle-spot", type=int, default=1); p.add_argument("--idle-nodes", type=int, default=1); p.add_argument("--duration", type=int, default=300); p.add_argument("--tag", default=""); a = p.parse_args()
    find_load(); sig = a.signals.split(","); spec = {"signals": {s: int(s in sig) for s in ("inflight", "istio", "external")}}
    for x in filter(None, a.set.split(",")):
        q, v = x.split("="); d = spec; *path, last = q.split(".")
        for y in path: d = d.setdefault(y, {})
        d[last] = int(v)
    instance(**spec); D = a.duration; FAULT = FIS if D == 300 else FIS["long"]
    if a.leader: place_leader(a.leader)
    log(a.scenario, a.label, a.rep, "settling"); start = settle(base=spec.get("base", {}).get("replicas", 6), spot=a.idle_spot, nodes=a.idle_nodes); leader = keda()[1]; rec = Recorder(); rec.start(); time.sleep(30)
    surv, inj, stop, exp = "abc", {}, threading.Event(), None
    if a.scenario == "normal": t0 = time.time()
    elif a.scenario in ("surge", "nocap", "spotshort", "falsealarm"):
        if a.scenario == "nocap": exp, inj["ice_at"] = fis(FAULT["no_capacity"][a.zone])
        if a.scenario == "spotshort":
            used = json.loads(k("get", "nodepool", "surge-spot", "-o", "json"))["status"]["resources"]["cpu"]; k("patch", "nodepool", "surge-spot", "--type=merge", "-p", json.dumps({"spec": {"limits": {"cpu": used}}}))
        if "external" in sig:
            pod = items("pods", "-n", "signals", "-l", "app=collector")[0]["metadata"]["name"]; k("create", "--raw", f"/api/v1/namespaces/signals/pods/{pod}:9100/proxy/replay/start", "-f", "-", inp="{}"); inj["signal_at"] = time.time()
            if a.scenario != "falsealarm": time.sleep(a.lead)
        t0 = time.time()
        if a.scenario != "falsealarm": [plan(z, [{"at": t0 - 5, "rps": NORMAL}, {"at": t0, "rps": PEAK, "ramp": RAMP}]) for z in "abc"]
    elif a.scenario == "zone":
        surv = "abc".replace(a.zone, ""); before = acls(); threading.Thread(target=guard, args=(before, stop), daemon=True).start()
        # the clients get their plan before the cut, the one in the dark zone cannot be reached afterwards
        exp, t0 = fis(FAULT["zone_down"][a.zone])
        for z in surv: plan(z, [{"at": t0, "rps": NORMAL}, {"at": t0 + a.delay, "rps": NORMAL * 1.5}])
    elif a.scenario == "reclaim": exp, t0 = fis(FIS["spot_reclaim"][a.zone])
    elif a.scenario == "reclaimall":   # every Spot node of the lab, all zones at once
        with concurrent.futures.ThreadPoolExecutor() as ex: t0 = min(t for _, t in ex.map(lambda z: fis(FIS["spot_reclaim"][z]), "abc"))
    log("t0"); time.sleep(max(0, t0 + D + 5 - time.time()))
    for z in surv: plan(z, [{"at": time.time(), "rps": NORMAL}])
    if a.scenario == "spotshort": k("patch", "nodepool", "surge-spot", "--type=merge", "-p", '{"spec":{"limits":{"cpu":"64"}}}')
    stop.set(); rec.on = False; rec.join(20)
    per = {z: result(z, t0 - 30, t0 + D) for z in surv}
    if a.scenario == "zone":
        for _ in range(60):
            try: per[a.zone] = result(a.zone, t0 - 30, t0 + D); break
            except RuntimeError: time.sleep(5)
        inj["foreign_acls_unchanged"] = acls() == before
    bounds = per[surv[0]]["bounds"]; sec = lambda zs: merge([per[z]["seconds"] for z in zs]); cut = lambda s, x, y: [q for q in s if t0 + x <= q["t"] < t0 + y]
    s = sec(surv); w = cut(s, 0, D)
    out = {"scenario": a.scenario, "label": a.label, "rep": a.rep, "zone": a.zone if a.scenario in ("zone", "reclaim", "nocap") else None, "signals": sig, "note": a.note, "keda_leader": leader, "duration_s": D, "config": {"set": a.set, "tag": a.tag, "retries": json.loads(k("get", "virtualservice", "web", "-n", "web", "-o", "json"))["spec"]["http"][0].get("retries"), "spare_pods": sum(x["spec"].get("replicas", 0) for x in items("deploy", "-n", "web", "-l", "app=spare"))}, "utc": time.strftime("%Y-%m-%dT%H:%MZ", time.gmtime(t0)),
           **({"delay_s": a.delay} if a.scenario == "zone" else {}), **({"lead_s": a.lead} if "external" in sig else {}), "sent": sum(q["sent"] for q in w), "failed": sum(map(failed, w)), "by_client": {z: {"sent": sum(q["sent"] for q in c), "failed": sum(map(failed, c))} for z in surv for c in [cut(per[z]["seconds"], 0, D)]}, "fail_pct": fail_pct(w), "fail_pct_first_120s": fail_pct(cut(s, 0, 120)),
           "recovery_s": recovery(s, bounds, t0), "p99_ms_before": quantile(cut(s, -30, 0), bounds), "p99_ms": quantile(w, bounds), "codes": dict(sum((collections.Counter(q["codes"]) for q in w), collections.Counter())),
           "same_zone_pct": round(statistics.mean(shares(cut(per[z]["seconds"], 0, D))["zone"].get(az, 0) for az, z in AZ.items() if z in surv), 1), "answered_by": shares(w)["tier"], "cost": cost(rec.nodes, t0, t0 + D), "injection": {q: round(v - t0, 1) if q.endswith("_at") else v for q, v in inj.items()},
           "timeline": [[round(t - t0, 1), v] for t, v in rec.log], "per_10s": [[x, fail_pct(cut(s, x, x + 10)), quantile(cut(s, x, x + 10), bounds), sum(q["sent"] for q in cut(s, x, x + 10)) / 10] for x in range(-30, D, 10)]}
    if a.zone in per and a.scenario == "zone": d = cut(per[a.zone]["seconds"], 0, a.delay); out["dark_zone_clients_until_moved"] = {"fail_pct": fail_pct(d), "sent": sum(q["sent"] for q in d)}
    inv = {v: q for q, v in AZ.items()}
    for name, q in {"inflight": 'sum by (zone) (web_inflight)', "rps": 'sum by (zone) (rate(istio_requests_total{reporter="destination",destination_canonical_service="web"}[20s]))', "external": "max(external_signal_extra_pods_per_zone)"}.items():
        out.setdefault("prometheus", {})[name] = {AZ.get(r["metric"].get("zone"), "all"): [[round(float(t) - t0), round(float(v), 1)] for t, v in r["values"]] for r in prom(q, t0 - 30, t0 + 240)}
    d = f"{ROOT}/measurements/eks"; os.makedirs(d, exist_ok=True); f = f"{d}/{a.label}{'-' + a.tag if a.tag else ''}-{a.scenario}-{a.zone if out['zone'] else 'all'}-{'+'.join(sig)}{'-d%d' % a.delay if a.scenario == 'zone' and a.delay != 60 else ''}{'-lead%d' % a.lead if 'external' in sig and a.scenario == 'surge' else ''}{'-%ds' % D if D != 300 else ''}-{a.rep}.json"
    json.dump(out, open(f, "w"), separators=(",", ":")); log("done", os.path.basename(f), {q: out[q] for q in ("fail_pct", "fail_pct_first_120s", "recovery_s", "p99_ms", "same_zone_pct", "answered_by", "cost")})
    if exp and a.scenario in ("zone", "nocap"): sh("aws", "fis", "stop-experiment", "--region", E["AWS_REGION"], "--id", exp, check=False)
if __name__ == "__main__": main()
