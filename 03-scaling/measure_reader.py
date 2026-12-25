#!/usr/bin/env python3
"""Aurora: from a jump of the load to the first query that a new reader answers (CRITERIA.md C).   measure_reader.py calibrate | run [LOW HIGH]
Aurora Auto Scaling adds the reader. The names of the instances stay in $WORK; the results only say "first" and "new"."""
import datetime
from lib import *
CLUSTER = f"{E['NAME']}-aurora"; FIRST = f"{CLUSTER}-reader"; RES = ["--service-namespace", "rds", "--scalable-dimension", "rds:cluster:ReadReplicaCount", "--resource-id", f"cluster:{CLUSTER}"]
def instances(): return {i["DBInstanceIdentifier"]: i["DBInstanceStatus"] for i in aws("rds", "describe-db-instances", "--filters", f"Name=db-cluster-id,Values={CLUSTER}")["DBInstances"]}
def target(most): aws("application-autoscaling", "register-scalable-target", *RES, "--min-capacity", "1", "--max-capacity", str(most))
def policy(): aws("application-autoscaling", "put-scaling-policy", *RES, "--policy-name", f"{CLUSTER}-cpu", "--policy-type", "TargetTrackingScaling", "--target-tracking-scaling-policy-configuration", json.dumps({"TargetValue": 60.0, "PredefinedMetricSpecification": {"PredefinedMetricType": "RDSReaderAverageCPUUtilization"}, "ScaleOutCooldown": 60, "ScaleInCooldown": 60}))
def when(t): return datetime.datetime.fromisoformat(t.replace("Z", "+00:00")).timestamp() if isinstance(t, str) else t
def activities(since): return sorted((when(x["StartTime"]), "out" if "to 2" in x["Description"] else "in" if "to 1" in x["Description"] else "other") for x in aws("application-autoscaling", "describe-scaling-activities", *RES)["ScalingActivities"] if when(x["StartTime"]) >= since)
def cpu(a, b, who=FIRST):
    d = aws("cloudwatch", "get-metric-statistics", "--namespace", "AWS/RDS", "--metric-name", "CPUUtilization", "--dimensions", f"Name=DBInstanceIdentifier,Value={who}", "--start-time", iso(a), "--end-time", iso(b), "--period", "60", "--statistics", "Average")["Datapoints"]
    return sorted([int(when(x["Timestamp"])), round(x["Average"], 1)] for x in d)
def iso(t): return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(t))
def calibrate(loads=(60, 120, 180, 240, 300, 360, 420), before=()):
    """Two minutes per step, the CPU of the second one. Stops when the reader is full."""
    rows = []
    for rps in loads:
        a = (int(time.time()) // 60 + 1) * 60; rate("reader-load", rps, a + 125 - time.time()); time.sleep(a + 122 - time.time()); d = result("reader-load", a + 60, a + 120); q = {x: brief(s, d["bounds"], a + 60, a + 120)[0] for x, s in d["kinds"].items()}; rows.append([rps, a, q]); log(rps, {x: (v["failed"], v["p50_ms"], v["p99_ms"]) for x, v in q.items()})
        if any(v["failed"] or (v["p99_ms"] or 9999) > 500 for v in q.values()): break
    time.sleep(150); out = [{"rps": r, "cpu_pct": next((v for t, v in cpu(a + 60, a + 120)), None), "p99_ms": {x: v["p99_ms"] for x, v in q.items()}, "failed": sum(v["failed"] for v in q.values())} for r, a, q in rows]; out = [*before, *out]; save("reader-calibration", {"steps": out}); log(out); return out
def full(steps):
    """The first steps may end far below 80 %: go on until the reader is nearly full, so that no load is a guess."""
    return steps if max(x["cpu_pct"] or 0 for x in steps) >= 85 else calibrate((700, 1000, 1300, 1600, 1900, 2200), steps)
def levels(steps, want=(35, 80)):
    """The loads that give 35 % and 80 % of the CPU, on straight lines between the steps of the calibration, rounded to 5."""
    s = [(0, 0)] + [(x["rps"], x["cpu_pct"]) for x in steps if x["cpu_pct"]]; out = []
    for w in want: (r0, c0), (r1, c1) = next(((a, b) for a, b in zip(s, s[1:]) if a[1] < w <= b[1]), s[-2:]); out.append(5 * round((r0 + (w - c0) * (r1 - r0) / (c1 - c0)) / 5))
    return out
def run(rep, low, high, watch=300):
    n = f"reader-{rep}"; T = time.time
    while True:
        i = instances()
        if set(i) == {FIRST, f"{CLUSTER}-writer"} and set(i.values()) == {"available"}: break
        time.sleep(10)
    rate("reader-load", low, 3600); target(2); policy(); log("calm", rep); time.sleep(150); rate("reader-load", high, 3600); t0 = int(T()); seen, dns, down = {}, None, None; log("load up")
    def look():
        for x, s in instances().items():
            h = seen.setdefault(x, [])
            if not h or h[-1][1] != s: h.append((T(), s)); log(x[:26], s)
    new = None
    while T() - t0 < 1800:
        look(); new = next((x for x in seen if x not in (FIRST, f"{CLUSTER}-writer")), None)
        if new and any(s == "available" for _, s in seen[new]) and T() - next(t for t, s in seen[new] if s == "available") > watch: break
        time.sleep(4)
    if not new: rate("reader-load", 0, 0); raise SystemExit("no new reader in 30 minutes")
    rate("reader-load", low, 1800); time.sleep(20); target(1); t1 = int(T()); log("scale in")
    while T() - t1 < 1500:
        try: look(); live = instances()
        except RuntimeError: continue
        if new not in live: break
        time.sleep(4)
    gone = T(); acts = activities(t0); time.sleep(45); end = int(T()); d = result("reader-load", t0 - 60, end); rate("reader-load", 0, 0); keep(n, {"t0": t0, "t1": t1, "seen": seen, "acts": acts, "raw": d})
    o = {"kind": "reader", "rep": rep, "utc": stamp(t0), "rps": [low, high], "scale_in_told_s": t1 - t0, "status_new": [[rel(t, t0), s] for t, s in seen[new]], "gone_s": rel(gone, t0), "autoscaling": [[rel(t, t0), s] for t, s in acts]}
    first_dns = None; base = d["dns"].get(str(t0 - 5)); names = sorted({a for v in d["dns"].values() for a in v}); o["dns_answers"] = len(names)
    fresh = next((int(t) for t, v in sorted(d["dns"].items(), key=lambda q: int(q[0])) if int(t) > t0 and v != base and v != ["error"]), None); o["dns_first_new_s"] = rel(fresh, t0); o["dns_errors"] = sum(v == ["error"] for v in d["dns"].values())
    avail = next(t for t, s in seen[new] if s == "available")
    for kind, secs in d["kinds"].items():
        f = lambda a, b: brief(secs, d["bounds"], a, b); hit = [s["t"] for s in secs if s["by"].get(new)]; share = []
        for x in range(0, end - t0, 10):
            _, by = f(t0 + x, t0 + x + 10); share.append([x, round(100 * by[new] / sum(by.values()), 1) if by else None])
        o[kind] = {"first_query_on_new_s": rel(min(hit), t0) if hit else None, "share_new_at_end_pct": next((s for x, s in share if x >= t1 - t0 - 40), None), "share_new_per_10s": share, "before": f(t0 - 60, t0)[0], "growing": f(t0, avail)[0], "after_available": f(avail, t1 - 25)[0], "last_60s_before_scale_in": f(t1 - 85, t1 - 25)[0], "shrinking": f(t1, end)[0], "per_10s": series(secs, d["bounds"], t0, -60, end - t0, 10)}
    o["cpu"] = {"first": [[rel(t, t0), v] for t, v in cpu(t0 - 120, end)], "new": [[rel(t, t0), v] for t, v in cpu(t0, end, new)]}; save(n, o)
    log(n, o["status_new"], o["dns_first_new_s"], {q: {x: o[q][x] for x in ("first_query_on_new_s", "share_new_at_end_pct")} | {x: (o[q][x]["fail_pct"], o[q][x]["p99_ms"]) for x in ("growing", "after_available", "last_60s_before_scale_in", "shrinking")} for q in ("kept", "renewed")})
if __name__ == "__main__":
    if sys.argv[1] == "calibrate": calibrate()
    else:
        lo, hi = map(float, sys.argv[2:4]) if len(sys.argv) > 3 else levels(full(load("reader-calibration")["steps"])); log("load", lo, "to", hi)
        for rep in (1, 2, 3):
            if not have(f"reader-{rep}"): run(rep, lo, hi)
