#!/usr/bin/env python3
"""Adds the requests in flight per Pod to results/*.json, from the Prometheus of the lab. Run it before the cluster is removed.
skew: Pods of zone a, mean of the last two minutes. even: Pods of every zone, plain path, mean of the whole span."""
import collections, glob, json, os, statistics, sys
H = os.path.dirname(os.path.abspath(__file__)); sys.path.insert(0, f"{H}/../bench")
from run import E, prom
mean = lambda v: round(statistics.mean(float(x[1]) for x in v), 1)
for p in sorted(glob.glob(f"{H}/results/even-*.json") + glob.glob(f"{H}/results/skew-*.json")):
    n = os.path.basename(p)[:-5]; o = json.load(open(p)); r = json.load(open(f"{E['WORK']}/locality/{n}.json")); a, b = r["from"], r["to"]
    if o["kind"] == "skew":
        for ns in ("mesh", "plain"):   # only the Pods that are still there at the end
            q = prom(f'sum by (pod) (locality_inflight{{namespace="{ns}",pod=~"web-a-.*"}})', a, b, 30)
            o[ns]["inflight_per_pod_zone_a_last_120s"] = sorted((mean(s["values"][-4:]) for s in q if float(s["values"][-1][0]) > b - 45), reverse=True)
    else:
        m = collections.defaultdict(list)
        for s in prom('sum by (pod) (locality_inflight{namespace="plain"})', a, b, 5): m[s["metric"]["pod"][4]].append(mean(s["values"]))
        o["plain"]["inflight_per_pod"] = {z: sorted(v, reverse=True) for z, v in sorted(m.items())}
    json.dump(o, open(p, "w"), separators=(",", ":")); print(n)
