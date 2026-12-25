#!/usr/bin/env python3
"""CPU: throttling at a given mean, and which signal scales out sooner (CRITERIA.md A).   measure_cpu.py calibrate | throttle | signal
Needs the environment of scripts/lib.sh and deploy.sh servers; signal also needs manifests/scalers.yaml, applied with INFLIGHT_TARGET."""
import statistics
from lib import *
LIMITS = ["free", "limit", "limit-p1", "limit-p4"]; SIGNALS = ["by-cpu", "by-inflight"]
def stat(app, a, b): return call("scaling", f"app={app}", f"/stat?from={int(a)}&to={int(b)}")
def used(s):
    x, y = s["samples"][0], s["samples"][-1]; dt = (y["t_ms"] - x["t_ms"]) / 1000; n = y["periods"] - x["periods"]; h = y["throttled"] - x["throttled"]
    busy = [(q["usage_us"] - p["usage_us"]) / 1000 / (q["t_ms"] - p["t_ms"]) for p, q in zip(s["samples"], s["samples"][1:])]
    return {"gomaxprocs": s["gomaxprocs"], "cpus": s["cpus"], "cores": round((y["usage_us"] - x["usage_us"]) / 1e6 / dt, 3), "busiest_second_cores": round(max(busy), 3), "periods": n, "throttled_pct": round(100 * h / n, 2) if n else None,
            "throttled_ms_per_s": round((y["throttled_us"] - x["throttled_us"]) / 1000 / dt, 1), "inflight": round(statistics.mean(q["inflight"] for q in s["samples"]), 2)}
def scale(apps, n):
    for a in apps: k("scale", "deploy", a, "-n", "scaling", f"--replicas={n}")
    for a in apps if n else []: sh("kubectl", "rollout", "status", "-n", "scaling", f"deploy/{a}", "--timeout=280s", t=290)

def calibrate():
    """CPU time of one request on a node of its own, at a low rate."""
    scale(LIMITS, 1); time.sleep(5); rate("free-load", 10, 50); time.sleep(8); a = int(time.time()) + 1; time.sleep(34); b = a + 30
    d = result("free-load", a, b); q, _ = brief(d["seconds"], d["bounds"], a, b); ms = used(stat("free", a, b))["cores"] / (q["sent"] / 30) * 1000
    o = {"cpu_ms_per_request": round(ms, 2), "rps_per_core": round(1000 / ms, 1), "p50_ms": q["p50_ms"]}; save("cpu-calibration", o); log(o)
def throttle(run=60):
    c = load("cpu-calibration")["rps_per_core"]; scale(LIMITS, 1); time.sleep(5)
    for rep in (1, 2, 3):
        for level in (50, 70, 85):
            n = f"throttle-{level}-{rep}"
            if have(n): continue
            rps = c * level / 100; both(lambda a: rate(f"{a}-load", rps, run + 16), LIMITS); time.sleep(8); a = int(time.time()) + 1; time.sleep(run + 4); b = a + run
            o = {"kind": "throttle", "level": level, "rep": rep, "utc": stamp(a), "rps": round(rps, 1), "span_s": run}
            for app in LIMITS: d = result(f"{app}-load", a, b); o[app] = brief(d["seconds"], d["bounds"], a, b)[0] | used(stat(app, a, b))
            save(n, o); log(n, {x: [o[x][y] for y in ("cores", "throttled_pct", "p50_ms", "p99_ms", "inflight", "failed")] for x in LIMITS}); time.sleep(6)
    scale(LIMITS, 0)
def steady(a, old):
    p = alive("scaling", f"app={a}"); return len(p) == 3 and min(map(age, p)) >= old
def signal(calm=75, surge=180, old=360):   # old: the autoscaler leaves out the CPU of a Pod that is not Ready in its first five minutes
    c = load("cpu-calibration")["rps_per_core"]; lo, hi = 3 * c * .4, 3 * c * 1.2
    for rep in (1, 2, 3):
        n = f"signal-{rep}"
        if have(n): continue
        t = time.time(); told = 0
        while time.time() - t < calm or not all(steady(a, old) for a in SIGNALS):   # metrics-server has to know the calm load first
            if time.time() - told > 60: both(lambda a: rate(f"{a}-load", lo, 150), SIGNALS); told = time.time()
            if time.time() - t > 1500: raise SystemExit("not at three Pods")
            time.sleep(3)
        both(lambda a: rate(f"{a}-load", lo, 150), SIGNALS); w = Pods("scaling", "part=server"); w.start(); time.sleep(22)
        both(lambda a: rate(f"{a}-load", hi, surge + 4), SIGNALS); t0 = int(time.time()); time.sleep(surge + 7); w.on = False
        o = {"kind": "signal", "rep": rep, "utc": stamp(t0), "rps": [round(lo, 1), round(hi, 1)], "pods_needed_at_70": round(hi / c / .7, 2)}
        for a in SIGNALS:
            d = result(f"{a}-load", t0 - 20, t0 + surge); f = lambda x, y: brief(d["seconds"], d["bounds"], t0 + x, t0 + y); q, by = f(0, surge)
            o[a] = q | {"before": f(-20, 0)[0], "last_60s": f(surge - 60, surge)[0], "wanted": [[rel(t, t0), r] for t, r in w.want[a]], "new_pods_ready_s": sorted(rel(x["ready"], t0) for x in w.pods.values() if x["app"] == a and x["seen"] > t0 and x.get("ready")), "answered_by": len(by), "per_5s": series(d["seconds"], d["bounds"], t0, -20, surge)}
        save(n, o); log(n, {a: [o[a][x] for x in ("wanted", "new_pods_ready_s", "bad", "failed")] + [o[a]["last_60s"]["p99_ms"]] for a in SIGNALS})
if __name__ == "__main__": {"calibrate": calibrate, "throttle": throttle, "signal": signal}[sys.argv[1]]()
