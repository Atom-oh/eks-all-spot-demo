#!/usr/bin/env python3
"""The run list of CRITERIA.md. usage: batch.py A|B|signals ; finished runs are skipped, a failed one is tried again once."""
import glob, os, subprocess, sys, time
H = os.path.dirname(os.path.abspath(__file__)); OUT = f"{H}/../measurements/eks"
ZONES = "abcab"
def r(label, sc, rep, *x): return [sc, "--label", label, "--rep", str(rep), *x]
def compare(l): return [r(l, "zone", i + 1, "--zone", z) for i, z in enumerate(ZONES)] + [r(l, "reclaim", i + 1, "--zone", z) for i, z in enumerate(ZONES)] + [r(l, "zone", i + 1, "--zone", z, "--delay", "10") for i, z in enumerate("ab")]
RUNS = {
    "A": [r("A", "normal", i + 1) for i in range(5)] + compare("A")
         + [r("A", "surge", i + 1, "--signals", s) for i in range(3) for s in ("inflight", "istio", "inflight,istio")]
         + [r("A", "nocap", i + 1, "--zone", z) for i, z in enumerate("abc")] + [r("A", "spotshort", i + 1) for i in range(3)],
    "B": [x + ["--leader", "c" if x[0] == "zone" and x[4] == "1" and "--delay" not in x else "b"] for x in compare("B")],   # where the leader was in the paired A run
    "signals": [r("A", "surge", i + 1, "--signals", "inflight,external", "--lead", l) for i in range(3) for l in ("60", "0")] + [r("A", "falsealarm", i + 1, "--signals", "inflight,external") for i in range(3)],
}
def name(a):   # the same rule as in run.py
    g = lambda f, d=None: a[a.index(f) + 1] if f in a else d
    sc, sig = a[0], g("--signals", "inflight").split(",")
    z = g("--zone", "a") if sc in ("zone", "reclaim", "nocap") else "all"
    return f"{g('--label')}-{sc}-{z}-{'+'.join(sig)}" + (f"-d{g('--delay')}" if sc == "zone" and g("--delay", "60") != "60" else "") + (f"-lead{g('--lead', '60')}" if "external" in sig and sc == "surge" else "") + f"-{g('--rep')}.json"
todo = RUNS[sys.argv[1]]
if "--list" in sys.argv: print("\n".join(map(name, todo))); sys.exit()
for a in todo:
    if os.path.exists(f"{OUT}/{name(a)}"): continue
    for attempt in (1, 2):
        # kubectl must not go through the API network interface of the zone that is about to be cut
        if a[0] == "zone": subprocess.run([f"{H}/../scripts/02-tunnel.sh", "start", a[a.index("--zone") + 1]], check=True)
        p = subprocess.run([sys.executable, f"{H}/run.py", *a])
        if p.returncode == 0 and os.path.exists(f"{OUT}/{name(a)}"): break
        print("FAILED", name(a), "attempt", attempt, flush=True); time.sleep(30)
    else: sys.exit(f"giving up at {name(a)}")
print("BATCH DONE", sys.argv[1])
