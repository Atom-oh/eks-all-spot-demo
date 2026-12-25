#!/usr/bin/env python3
"""Database connections: the application scales out until the database has no connection left (CRITERIA.md B).   measure_db.py
over    15 connections per Pod, whatever the number of Pods
ready   the same, but a Pod is Ready only when its pool is full
budget  7 per Pod: the usable connections divided by the largest number of Pods"""
from lib import *
CASES = {"over": ("15", ""), "ready": ("15", "yes"), "budget": ("7", "")}; LOW, HIGH = 100, 1000
def run(case, rep, calm=30, surge=150):
    pool, strict = CASES[case]; k("annotate", "scaledobject", "db", "-n", "scaling", "autoscaling.keda.sh/paused-replicas=0", "--overwrite")
    t = time.time()
    while items("pods", "-n", "scaling", "-l", "app=db"):   # every connection of the last run has to be gone
        if time.time() - t > 180: raise SystemExit("old Pods stay")
        time.sleep(2)
    k("set", "env", "deploy/db", "-n", "scaling", f"POOL={pool}", f"READY_NEEDS_DB={strict}"); k("annotate", "scaledobject", "db", "-n", "scaling", "autoscaling.keda.sh/paused-replicas=4", "--overwrite")
    while len(alive("scaling", "app=db")) != 4: time.sleep(2)
    rate("db-load", LOW, 120); time.sleep(8); k("annotate", "scaledobject", "db", "-n", "scaling", "autoscaling.keda.sh/paused-replicas-"); w = Pods("scaling", "app=db"); w.start(); time.sleep(calm)
    rate("db-load", HIGH, surge + 4); t0 = int(time.time()); time.sleep(surge + 7); w.on = False; d = result("db-load", t0 - 25, t0 + surge); f = lambda x, y: brief(d["seconds"], d["bounds"], t0 + x, t0 + y); q, by = f(0, surge)
    conns, opening = ([[int(float(t)) - t0, int(float(v))] for r in prom(f'sum({m}{{namespace="scaling",pod=~"db-.*"}})', t0 - 20, t0 + surge) for t, v in r["values"]] for m in ("app_pool_total", "app_pool_opening")); new = [x for x in w.pods.values() if x["seen"] > t0]
    o = {"kind": "db", "case": case, "rep": rep, "utc": stamp(t0), "pool": int(pool), "ready_needs_db": bool(strict), "rps": [LOW, HIGH]} | q | {"before": f(-25, 0)[0], "first_20s": f(0, 20)[0], "last_60s": f(surge - 60, surge)[0], "wanted": [[rel(t, t0), r] for t, r in w.want["db"]], "new_pods": len(new), "new_pods_ready_s": sorted(rel(x["ready"], t0) for x in new if x.get("ready")),
         "answered_by": len(by), "connections": conns, "opening": opening, "connections_max": max((v for _, v in conns), default=None), "per_5s": series(d["seconds"], d["bounds"], t0, -25, surge)}
    save(f"db-{case}-{rep}", o); log(case, rep, {x: o[x] for x in ("codes", "fail_pct", "wanted", "new_pods", "new_pods_ready_s", "connections_max")}, "last 60 s", o["last_60s"]["fail_pct"], o["last_60s"]["p99_ms"])
if __name__ == "__main__":
    for rep in (1, 2, 3):
        for case in CASES if rep % 2 else reversed(CASES):
            if not have(f"db-{case}-{rep}"): run(case, rep)
