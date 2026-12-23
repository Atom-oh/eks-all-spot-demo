#!/usr/bin/env python3
"""Which istiod does every proxy talk to, and is it in the same zone? Read only. usage: istiod_zones.py [namespace]"""
import collections, json, re, subprocess, sys, time
sh = lambda *a: subprocess.run(a, capture_output=True, text=True, check=True).stdout
Z = {(p["metadata"]["namespace"], p["metadata"]["name"]): p["metadata"]["labels"].get("topology.kubernetes.io/zone", "?")[-1] for p in json.loads(sh("kubectl", "get", "pods", "-A", "-o", "json"))["items"]}
hints = {e["targetRef"]["name"]: [z["name"][-1] for z in (e.get("hints") or {}).get("forZones", [])] for s in json.loads(sh("kubectl", "get", "endpointslice", "-n", "istio-system", "-l", "kubernetes.io/service-name=istiod", "-o", "json"))["items"] for e in s["endpoints"] or []}
c = collections.Counter()
for l in sh("istioctl", "proxy-status", "-v", "1").splitlines()[1:]:
    pod, ns = l.split()[0].rsplit(".", 1); d = re.search(r"\bistiod-\S+", l)
    if d and (len(sys.argv) < 2 or ns == sys.argv[1]) and (ns, pod) in Z: c[Z[ns, pod], Z.get(("istio-system", d[0]), "?")] += 1
n = sum(c.values()); same = sum(v for (a, b), v in c.items() if a == b)
cpu = collections.Counter()   # "topology-mode: Auto" empties the hints when Pods and CPUs per zone do not match; PreferSameZone should not care
for x in json.loads(sh("kubectl", "get", "nodes", "-o", "json"))["items"]:
    v = x["status"]["allocatable"]["cpu"]; cpu[x["metadata"]["labels"]["topology.kubernetes.io/zone"][-1]] += int(v[:-1]) / 1000 if v.endswith("m") else int(v)
print(json.dumps({"utc": time.strftime("%H:%M:%S", time.gmtime()), "allocatable_cpu": {z: round(v, 1) for z, v in sorted(cpu.items())}, "connections": n, "same_zone": same, "same_zone_pct": round(100 * same / n, 1) if n else None, "proxy>istiod": {f"{a}>{b}": v for (a, b), v in sorted(c.items())},
                  "hints": sorted([Z.get(("istio-system", d), "?"), h] for d, h in hints.items())}))
