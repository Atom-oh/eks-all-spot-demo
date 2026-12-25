#!/usr/bin/env python3
"""Adds the bytes of the VPC flow logs to results/*.json. Run it ten minutes after the last run: the logs come late.
Only what a sender reported ("egress") counts, so no packet counts twice. A record that crosses the edge of the measured
span counts for the part of its time that lies inside. usage: flow.py [RUN ...]"""
import collections, glob, gzip, ipaddress, json, os, re, subprocess, sys
H = os.path.dirname(os.path.abspath(__file__)); KIND = ("mesh", "plain", "istiod", "dns", "metrics scrape", "other")
def kind(a, b, sp, dp):
    """a, b: [namespace, app, zone] of both ends or None"""
    for x in (a, b):
        if x and x[1] == "web" and x[0] in ("mesh", "plain") and 8080 in (sp, dp): return x[0]
    if 15012 in (sp, dp): return "istiod"
    if 53 in (sp, dp): return "dns"
    if any(x and x[1] in ("prometheus", "usage") for x in (a, b)): return "metrics scrape"
    return "other"
def share(start, end, a, b, stop=float("inf")):
    """Part of [start, end] inside [a, b). Both ends of a record are whole seconds that belong to it. The load ends at
    "stop", but idle connections keep the last record open for up to 30 seconds more: that time carried nothing."""
    end = max(start, min(end, int(stop)))
    return max(0, min(end + 1, b) - max(start, a)) / (end + 1 - start)
def add(lines, runs, zone_of):
    """runs: name -> {"from", "to", "stop", "addr", "n": counters}. zone_of: address -> zone by subnet, None outside."""
    bad = 0
    for l in lines:
        f = l.split()
        if len(f) != 11 or f[7] != "egress": continue
        if f[8] == "SKIPDATA": bad += 1
        if not f[4].isdigit(): continue
        s, d = f[0], f[1]; zs, zd = zone_of(s), zone_of(d)
        if not zs or not zd: continue
        for r in runs.values():
            p = share(int(f[5]), int(f[6]), r["from"], r["to"], r["stop"])
            if p:
                a, b = r["addr"].get(s), r["addr"].get(d); k = kind(a, b, int(f[2]), int(f[3])); w = "same_zone" if zs == zd else "other_zone"
                r["n"][k, w] += p * int(f[4])
                if k in ("mesh", "plain") and int(f[2]) == 8080: r["n"][k, "response"] += p * int(f[4])
    return bad
def table(n): return {k: {w: round(n[k, w]) for w in ("same_zone", "other_zone") + (("response",) if k in ("mesh", "plain") else ())} for k in KIND}
def main():
    E = os.environ; W = f"{E['WORK']}/locality"; tf = lambda *a: subprocess.run(["terraform", f"-chdir={H}/terraform", *a], capture_output=True, text=True, check=True).stdout.strip()
    nets = {z: ipaddress.ip_network(E["CIDR_" + z.upper()]) for z in "abc"}; cache = {}
    def zone_of(x):
        if x not in cache:
            try: cache[x] = next((z for z, n in nets.items() if ipaddress.ip_address(x) in n), None)
            except ValueError: cache[x] = None
        return cache[x]
    os.makedirs(f"{W}/logs", exist_ok=True); subprocess.run(["aws", "s3", "sync", "--only-show-errors", "--region", E["AWS_REGION"], f"s3://{tf('output', '-raw', 'bucket')}", f"{W}/logs"], check=True)
    names = sys.argv[1:] or [os.path.basename(f)[:-5] for f in glob.glob(f"{H}/results/*.json") if re.match(r"(even|skew)-", os.path.basename(f))]
    runs = {n: (lambda r: {"stop": r["to"] + 4} | r | {"n": collections.Counter()})(json.load(open(f"{W}/{n}.json"))) for n in names}; bad = 0
    for f in glob.glob(f"{W}/logs/**/*.gz", recursive=True): bad += add(gzip.open(f, "rt"), runs, zone_of)
    for n, r in sorted(runs.items()):
        p = f"{H}/results/{n}.json"; o = json.load(open(p)); o["flow_bytes"] = table(r["n"]); o["flow_vs_body_pct"] = {q: round(100 * r["n"][q, "response"] / o[q]["body_bytes"], 1) for q in ("mesh", "plain")}; json.dump(o, open(p, "w"), separators=(",", ":"))
        print(n, o["flow_vs_body_pct"], {q: (round(v["same_zone"] / 1e6, 1), round(v["other_zone"] / 1e6, 1)) for q, v in o["flow_bytes"].items()})
    print("records with skipped data:", bad)
if __name__ == "__main__": main()
