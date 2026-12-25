#!/usr/bin/env python3
"""Runs of part 2 (CRITERIA.md). Needs scripts/lib.sh (lab_env) and deploy.sh up.
  measure.py even   --cond off|on --rep N          the same load in every zone (A), with the istiod connections (C)
  measure.py skew   --cond off|on|scale --rep N    four times the load in zone a (B)
  measure.py istiod                                delete the istiod of zone a and watch where the proxies go (C)
  measure.py batch  even|skew                      everything of CRITERIA.md that is not there yet
Results: results/*.json, zones only. Addresses stay in $WORK/locality, flow.py needs them to read the flow logs."""
import argparse, base64, collections, concurrent.futures, json, os, subprocess, sys, time
H = os.path.dirname(os.path.abspath(__file__)); sys.path.insert(0, f"{H}/../bench")
from run import AZ, E, items, k, log, raw, ready, sh
OUT, PRIVATE = f"{H}/results", f"{E['WORK']}/locality"; os.makedirs(OUT, exist_ok=True); os.makedirs(PRIVATE, exist_ok=True)
NS, WARM, SPAN = ("mesh", "plain"), 30, 240
SERVICES = [("web", "mesh"), ("web", "plain"), ("istiod", "istio-system"), ("kube-dns", "kube-system")]
def each(f, xs):
    with concurrent.futures.ThreadPoolExecutor(8) as p: return list(p.map(f, xs))
def zone_of_nodes(): return {n["metadata"]["name"]: AZ.get(n["metadata"]["labels"].get("topology.kubernetes.io/zone")) for n in items("nodes")}
def patch(kind, name, ns, body): k("patch", kind, name, "-n", ns, "--type=merge", "-p", json.dumps(body))

def condition(c):
    """Set every switch, then restart both ends: an open connection stays where it is, whatever the Service says."""
    on = c != "off"
    for n, ns in SERVICES: patch("service", n, ns, {"spec": {"trafficDistribution": "PreferSameZone" if on else None}})
    patch("destinationrule", "web", "mesh", {"spec": {"trafficPolicy": {"loadBalancer": {"localityLbSetting": {"enabled": on}}}}})
    for ns in NS:
        if c != "scale": k("delete", "scaledobject", "--all", "-n", ns, "--ignore-not-found")
        for z in "abc": k("scale", "deploy", f"web-{z}", "-n", ns, "--replicas=3")
    each(lambda ns: k("rollout", "restart", "deploy", "-n", ns), NS)
    each(lambda x: sh("kubectl", "rollout", "status", "deploy", x[1], "-n", x[0], "--timeout=180s", t=200), [(ns, f"{a}-{z}") for ns in NS for a in ("web", "load") for z in "abc"])
    if c == "scale":
        inv = {v: q for q, v in AZ.items()}; tpl = open(f"{H}/manifests/scaler.yaml").read()
        for ns in NS:
            for z in "abc": k("apply", "-f", "-", inp=tpl.replace("${NS}", ns).replace("${ZONE}", inv[z]).replace("${Z}", z))
        for ns in NS: sh("kubectl", "wait", "scaledobject", "--all", "-n", ns, "--for=condition=Ready", "--timeout=90s", t=100)
    time.sleep(8)   # kube-proxy and the proxies hear about the last endpoints
def applied():
    d = {f"{ns}/{n}": json.loads(k("get", "service", n, "-n", ns, "-o", "json"))["spec"].get("trafficDistribution") for n, ns in SERVICES}
    return {"trafficDistribution": d, "localityLbSetting": json.loads(k("get", "destinationrule", "web", "-n", "mesh", "-o", "json"))["spec"]["trafficPolicy"]["loadBalancer"]["localityLbSetting"]}

class Clients:
    def __init__(s): s.pod = {(ns, z): next(p["metadata"]["name"] for p in items("pods", "-n", ns, "-l", f"app=load,zone-key={z}") if ready(p) and not p["metadata"].get("deletionTimestamp")) for ns in NS for z in "abc"}; s.key = {ns: base64.b64decode(json.loads(k("get", "secret", "control", "-n", ns, "-o", "json"))["data"]["key"]).decode() for ns in NS}
    def url(s, ns, z, path): return f"/api/v1/namespaces/{ns}/pods/{s.pod[ns, z]}:9100/proxy{path}"
    def rate(s, r): each(lambda q: raw(s.url(*q, "/rate"), {"rps": r[q[1]], "key": s.key[q[0]]}), list(s.pod))
    def result(s, a, b): return dict(zip(s.pod, each(lambda q: raw(s.url(*q, f"/result?from={int(a)}&to={int(b)}")), list(s.pod))))

def total(secs, key):
    c = collections.Counter()
    for s in secs: c.update(s[key])
    return c
def quantile(h, q, unit):
    """Upper edge of the histogram step that holds the quantile."""
    n, c = sum(h.values()), 0
    for i in sorted(h, key=int):
        c += h[i]
        if c >= q * n: return round((int(i) + 1) * unit, 2)
    return None
def numbers(by_zone):
    """by_zone: client zone -> seconds"""
    al = [s for v in by_zone.values() for s in v]; sent = sum(s["sent"] for s in al); ok = total(al, "codes")["200"]; same = sum(total(v, "zones")[z] for z, v in by_zone.items())
    return {"sent": sent, "failed": sent - ok, "fail_pct": round(100 * (sent - ok) / sent, 3) if sent else None, "codes": dict(total(al, "codes")), "same_zone_pct": round(100 * same / ok, 2) if ok else None, "body_bytes": sum(s["bytes"] for s in al),
            "p50_ms": quantile(total(al, "total"), .5, .1), "p99_ms": quantile(total(al, "total"), .99, .1), "way_same_p50_ms": quantile(total(al, "same"), .5, .05), "way_other_p50_ms": quantile(total(al, "other"), .5, .05)}
def istiod(): return json.loads(sh(sys.executable, f"{H}/../scripts/istiod_zones.py", "mesh", t=60))
def addresses():
    """address -> what it is. Written to the work folder only."""
    zone = zone_of_nodes(); m = {}
    for p in items("pods", "-A"):
        ip = p["status"].get("podIP")
        if ip and not p["spec"].get("hostNetwork"): m[ip] = [p["metadata"]["namespace"], p["metadata"]["labels"].get("app") or p["metadata"]["labels"].get("k8s-app") or p["metadata"]["labels"].get("app.kubernetes.io/name", "?"), zone.get(p["spec"].get("nodeName"))]
    for n in items("nodes"):
        for a in n["status"]["addresses"]:
            if a["type"] == "InternalIP": m[a["address"]] = ["", "node", zone[n["metadata"]["name"]]]
    return m
def pods_ready():
    c = collections.Counter(f"{ns}-{p['metadata']['labels']['zone-key']}" for ns in NS for p in items("pods", "-n", ns, "-l", "app=web") if ready(p)); return dict(sorted(c.items()))

def measure(kind, cond, rep):
    name = f"{kind}-{cond}-{rep}"; log(name, "switching"); condition(cond); c = Clients(); even = dict.fromkeys("abc", 200)
    c.rate(even); start = time.time(); time.sleep(WARM - 5)
    warm = {ns: numbers({z: v for (n, z), v in c.result(start + 5, time.time() - 3).items() if n == ns}) for ns in NS}; s = warm["mesh"]["same_zone_pct"]
    if s is None or not (23 <= s <= 43 if cond == "off" else s >= 95): c.rate(dict.fromkeys("abc", 0)); raise SystemExit(f"VOID {name}: same zone {s} % before the start, the switch did not take")
    time.sleep(max(0, start + WARM - time.time())); t0 = int(time.time()) + 1
    if kind == "skew": c.rate({"a": 400, "b": 100, "c": 100})
    addr, ready_at = addresses(), []
    con = istiod() if kind == "even" else None
    while time.time() < t0 + SPAN + 3:
        if kind == "skew": ready_at.append([round(time.time() - t0), pods_ready()]); addr |= addresses()
        time.sleep(min(10, max(0.1, t0 + SPAN + 3 - time.time())))
    r = c.result(t0, t0 + SPAN); stop = time.time(); c.rate(dict.fromkeys("abc", 0)); json.dump({"from": t0, "to": t0 + SPAN, "stop": stop, "addr": addr | addresses()}, open(f"{PRIVATE}/{name}.json", "w"))
    part = lambda ns, a=0, b=SPAN, zs="abc": numbers({z: [s for s in r[ns, z] if t0 + a <= s["t"] < t0 + b] for z in zs})
    out = {"kind": kind, "cond": cond, "rep": rep, "utc": time.strftime("%Y-%m-%dT%H:%MZ", time.gmtime(t0)), "span_s": SPAN, "applied": applied(), "warm_up": {ns: v["same_zone_pct"] for ns, v in warm.items()}, "istiod": con}
    for ns in NS: out[ns] = part(ns) | {"by_client": {z: part(ns, zs=z) for z in "abc"}}
    if kind == "skew":
        for ns in NS: out[ns] |= {"last_120s": part(ns, SPAN - 120), "per_10s_client_a": [[x, part(ns, x, x + 10, "a")["fail_pct"]] for x in range(0, SPAN, 10)]}
        out["pods_ready"] = [x for i, x in enumerate(ready_at) if not i or x[1] != ready_at[i - 1][1]]
    planned = 600 * SPAN; out["load_ok"] = all(out[ns]["sent"] >= .99 * planned for ns in NS)
    json.dump(out, open(f"{OUT}/{name}.json", "w"), separators=(",", ":")); log("done", name, {ns: {q: out[ns][q] for q in ("fail_pct", "same_zone_pct", "p50_ms", "p99_ms", "way_same_p50_ms", "way_other_p50_ms")} for ns in NS}, con and con["same_zone_pct"], out.get("pods_ready", [])[-1:])
    if not out["load_ok"]: os.rename(f"{OUT}/{name}.json", f"{PRIVATE}/{name}-void.json"); raise SystemExit(f"VOID {name}: the clients did not send the planned load")

def istiod_restart():
    condition("on"); before = istiod(); zone = zone_of_nodes(); p = next(p["metadata"]["name"] for p in items("pods", "-n", "istio-system", "-l", "app=istiod") if zone[p["spec"]["nodeName"]] == "a")
    t0 = time.time(); k("delete", "pod", p, "-n", "istio-system"); log("deleted the istiod of zone a"); rows = []
    while time.time() < t0 + 35 * 60:
        up = sum(ready(x) for x in items("pods", "-n", "istio-system", "-l", "app=istiod") if zone[x["spec"].get("nodeName")] == "a")
        try: v = istiod(); rows.append([round(time.time() - t0), up, v["proxy>istiod"]])
        except RuntimeError as e: log(str(e)[:100])
        time.sleep(20)
    json.dump({"kind": "istiod", "utc": time.strftime("%Y-%m-%dT%H:%MZ", time.gmtime(t0)), "before": before, "columns": ["seconds after the delete", "ready istiod in zone a", "proxy zone>istiod zone"], "changes": [x for i, x in enumerate(rows) if not i or x[1:] != rows[i - 1][1:]], "last_look_s": rows[-1][0]}, open(f"{OUT}/istiod-restart.json", "w"), separators=(",", ":"))
    log("done istiod")

BATCH = {"even": [("off", 1), ("on", 1), ("on", 2), ("off", 2), ("off", 3), ("on", 3)],
         "skew": [("off", 1), ("on", 1), ("scale", 1), ("on", 2), ("scale", 2), ("off", 2), ("scale", 3), ("off", 3), ("on", 3)]}
if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter); p.add_argument("what", choices=["even", "skew", "istiod", "batch"]); p.add_argument("which", nargs="?"); p.add_argument("--cond"); p.add_argument("--rep", type=int, default=1); a = p.parse_args()
    if a.what == "istiod": istiod_restart()
    elif a.what == "batch":
        for c, n in BATCH[a.which]:
            if not os.path.exists(f"{OUT}/{a.which}-{c}-{n}.json"): measure(a.which, c, n)
        log("BATCH DONE", a.which)
    else: measure(a.what, a.cond, a.rep)
