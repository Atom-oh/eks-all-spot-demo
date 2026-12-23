#!/usr/bin/env python3
"""What the containers and nodes used during a run (platform/usage.yaml), and the bytes between services per zone.
Records only, no verdict uses them. usage: usage.py NAMESPACE FROM TO   (epoch seconds)
CPU is the rate over one minute, sampled every 15 s: a shorter peak is flattened. p95 is over all Pods and moments together."""
import collections, json, re, sys, urllib.parse
STEP = 15

def quant(v, q=.95): v = sorted(v); return v[min(len(v) - 1, int(q * len(v)))] if v else None
def size(q):   # Kubernetes quantities: 400m, 128Mi, 2
    m = re.fullmatch(r"([\d.]+)(m|Ki|Mi|Gi|)", str(q)); return float(m[1]) * {"m": .001, "": 1, "Ki": 2**10, "Mi": 2**20, "Gi": 2**30}[m[2]]
def group(pod): return "ami-test" if pod.startswith("ami-") else re.sub(r"-([a-c])(-temp)?-.*", r"\2", pod)   # query-a-54c…-x -> query, book-b-temp-… -> book-temp
def summary(samples, request=None):
    """samples: numbers. None stays None, so that "no such metric" never reads as zero."""
    if not samples: return None
    r = {"max": max(samples), "p95": quant(samples)}
    return {a: round(b, 4) for a, b in (r | ({"max_of_request": r["max"] / request, "p95_of_request": r["p95"] / request} if request else {})).items()}
def split(rows):
    """[(source workload, zone of the receiving Pod, bytes)] -> bytes in the zone and across. Clients are pinned to the zone in their name."""
    t = collections.Counter()
    for src, zone, b in rows:
        m = re.search(r"-([a-c])$", src); t["unknown" if not m or not zone else "same_zone" if zone[-1] == m[1] else "other_zone"] += b
    return {q: round(t[q]) for q in ("same_zone", "other_zone", "unknown")}

def collect(ns, a, b):
    from run import items, prom, raw
    pod = next(p["metadata"]["name"] for p in items("pods", "-n", "monitoring", "-l", "app=usage") if any(c["type"] == "Ready" and c["status"] == "True" for c in p["status"]["conditions"]))
    def ask(q, span=True):
        r = raw(f"/api/v1/namespaces/monitoring/pods/{pod}:9090/proxy/api/v1/" + (f"query_range?query={urllib.parse.quote(q)}&start={int(a)}&end={int(b)}&step={STEP}" if span else f"query?query={urllib.parse.quote(q)}&time={int(b)}"))
        return r["data"]["result"]
    req = {}
    for p in items("pods", "-n", ns):
        for c in p["spec"].get("initContainers", []) + p["spec"]["containers"]: req[group(p["metadata"]["name"]), c["name"]] = {q: size(v) for q, v in c.get("resources", {}).get("requests", {}).items()}
    out = {"from": int(a), "to": int(b), "containers": {}, "nodes_cpu_share": {}}; S = collections.defaultdict(lambda: collections.defaultdict(list))
    sel = f'namespace="{ns}",container!=""'
    for what, q in (("cpu", f'rate(container_cpu_usage_seconds_total{{{sel}}}[1m])'), ("memory", f'container_memory_working_set_bytes{{{sel}}}'),
                    ("throttled", f'rate(container_cpu_cfs_throttled_periods_total{{{sel}}}[1m]) / (rate(container_cpu_cfs_periods_total{{{sel}}}[1m]) > 0)')):
        for r in ask(q): S[group(r["metric"]["pod"]), r["metric"]["container"]][what] += [float(v) for _, v in r["values"]]
    for (g, c), v in sorted(S.items()):
        n = req.get((g, c)) or req.get((g.removesuffix("-temp"), c), {}); out["containers"][f"{g}/{c}"] = {"cpu_cores": summary(v["cpu"], n.get("cpu")), "memory_mib": summary([x / 2**20 for x in v["memory"]], n["memory"] / 2**20 if "memory" in n else None),
            "throttled_share_of_periods": summary(v["throttled"]), "request": {"cpu": n.get("cpu"), "memory_mib": n["memory"] / 2**20 if "memory" in n else None}}
    N = collections.defaultdict(list)
    for r in ask('rate(container_cpu_usage_seconds_total{namespace="",container=""}[1m]) / on (instance) group_left () machine_cpu_cores'): N[r["metric"].get("pool") or "none"] += [float(v) for _, v in r["values"]]
    out["nodes_cpu_share"] = {p: summary(v) for p, v in sorted(N.items())}
    if ns == "fare":   # HTTP sizes as the receiving proxy counts them, without the bytes TLS and TCP add
        w = f"[{int(b - a)}s] @ {int(b)}"
        for d in ("request", "response"):
            out[f"{d}_bytes"] = split([(r["metric"].get("source_workload", ""), r["metric"].get("zone", ""), float(r["value"][1])) for r in prom(f'sum by (source_workload, zone) (increase(istio_{d}_bytes_sum{{reporter="destination",namespace="fare"}}{w}))')])
    else: out["bytes"] = None   # not in the mesh: there is no metric that names both ends
    return out
def attach(out, ns, a, b):
    """A record must never cost a run its result."""
    try: out["usage"] = collect(ns, a, b)
    except Exception as e: out["usage"] = {"error": f"{type(e).__name__}: {str(e)[-200:]}"}
if __name__ == "__main__": print(json.dumps(collect(sys.argv[1], float(sys.argv[2]), float(sys.argv[3])), indent=1))
