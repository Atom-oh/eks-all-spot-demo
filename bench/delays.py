#!/usr/bin/env python3
"""Where the time goes in the surge runs: load -> Prometheus -> HPA -> Pod Ready, seconds after the ramp began (median over zones).
usage: delays.py ; the recorder looks every 2 s and Prometheus every 5 s, so differences below about 5 s mean nothing."""
import glob, json, os, statistics as st
D = os.path.join(os.path.dirname(os.path.abspath(__file__)), "../measurements/eks")
CROSS = {"inflight": 7 * 3, "rps": 70 * 3}   # the value at which three Pods are no longer enough

def first(seq, ok): return next((t for t, v in seq if t > 0 and ok(v)), None)
def steps(d):
    out, tl = {}, d["timeline"]
    for z in "abc":
        for m, lim in CROSS.items(): out.setdefault(f"prom_{m}", []).append(first(d["prometheus"][m].get(z, []), lambda v: v > lim * 1.1))   # 1.1 is the HPA tolerance
        out.setdefault("hpa", []).append(first(tl, lambda v: (v["hpa"].get(z) or 0) > 1)); out.setdefault("first_pod", []).append(first(tl, lambda v: v["ready"].get(z, 0) > 1))
        top = max(v["desired"].get(z) or 0 for t, v in tl if t < 180)
        out.setdefault("all_pods", []).append(first(tl, lambda v: v["ready"].get(z, 0) >= top)); out.setdefault("peak_pods", []).append(top)
    return {k: (st.median(x) if (x := [q for q in v if q is not None]) else None) for k, v in out.items()}
if __name__ == "__main__":
    print("| signals | rep | in-flight visible | request rate visible | HPA reacts | first new Pod | all Pods | Pods per zone (Spot) | failed % first 120 s |\n|---|--:|--:|--:|--:|--:|--:|--:|--:|")
    for f in sorted(glob.glob(f"{D}/A-surge-*.json")):
        d = json.load(open(f)); s = steps(d); print("|", "+".join(d["signals"]), "|", d["rep"], "|", " | ".join(str(s[k]) for k in ("prom_inflight", "prom_rps", "hpa", "first_pod", "all_pods", "peak_pods")), "|", d["fail_pct_first_120s"], "|")
