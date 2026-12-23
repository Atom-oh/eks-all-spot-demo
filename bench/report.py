#!/usr/bin/env python3
"""Tables from measurements/eks and the A/B verdict exactly as frozen in CRITERIA.md section 4. usage: report.py [--json]"""
import glob, json, os, statistics as st, sys
D = os.path.join(os.path.dirname(os.path.abspath(__file__)), "../measurements/eks")
med = lambda v: st.median(v) if v else None
rec = lambda r: 300 if r["recovery_s"] is None else r["recovery_s"]   # not recovered inside the window counts as the whole window

def verdict(a, b, noise_pct):
    """a, b: runs of one scenario in pair order. Returns (adopt, reasons)."""
    why, win = [], False
    for name, f, margin in (("fail_pct", lambda r: r["fail_pct"], 0.5), ("recovery_s", rec, 20)):
        x, y = list(map(f, a)), list(map(f, b)); mx, my = med(x), med(y)
        if name == "fail_pct" and noise_pct > 0.5: why.append("fail_pct: A/A noise too large, not used"); continue
        better, cut = sum(q < p for p, q in zip(x, y)), mx - my
        ok = mx > 0 and cut / mx >= 0.3 and cut >= margin and better >= 4
        why.append(f"{name}: A {mx} B {my}, {better}/{len(x)} pairs better -> {'meets' if ok else 'does not meet'} the bar"); win |= ok
    ca, cb = med([r["cost"]["usd"] for r in a]), med([r["cost"]["usd"] for r in b]); up = (cb / ca - 1) * 100 if ca else 0
    why.append(f"cost {up:+.1f} %"); return win and up <= 15, why

def worse(a, b):
    out = []
    for name, f, floor in (("fail_pct", lambda r: r["fail_pct"], 0.1), ("recovery_s", rec, 5)):
        x, y = med(list(map(f, a))), med(list(map(f, b)))
        if y - x >= floor and y > 1.1 * x: out.append(name)
    return out

def main():
    runs = [json.load(open(f)) for f in sorted(glob.glob(f"{D}/*.json"))]; g = {}
    for r in runs:
        if r["label"] == "P": continue
        key = (r["scenario"], "+".join(r["signals"]), r.get("delay_s"), r.get("lead_s")); g.setdefault(key, {}).setdefault(r["label"], []).append(r)
    for v in g.values():
        for l in v.values(): l.sort(key=lambda r: r["rep"])
    rows = []
    for (sc, sig, d, lead), v in sorted(g.items(), key=str):
        for l, rs in sorted(v.items()):
            f = [r["fail_pct"] for r in rs]
            rows.append({"scenario": sc, "signals": sig, "delay": d, "lead": lead, "label": l, "n": len(rs), "fail_pct": med(f), "fail_range": [min(f), max(f)], "fail_first_120s": med([r["fail_pct_first_120s"] for r in rs]), "recovery_s": med(list(map(rec, rs))),
                         "recovery_all": [r["recovery_s"] for r in rs], "p99_ms": med([r["p99_ms"] or 9999 for r in rs]), "same_zone_pct": med([r["same_zone_pct"] for r in rs]), "spot_pct": med([r["answered_by"].get("spot", 0) for r in rs]), "usd": med([r["cost"]["usd"] for r in rs])})
    print("| scenario | signals | delay/lead | plan | n | failed % (min-max) | first 120 s % | recovery s | p99 ms | same zone % | answered by Spot tier % | USD per 5 min |\n|---|---|---|---|--:|--:|--:|--:|--:|--:|--:|--:|")
    for r in rows: print(f"| {r['scenario']} | {r['signals']} | {r['delay'] or r['lead'] or ''} | {r['label']} | {r['n']} | {r['fail_pct']} ({r['fail_range'][0]}-{r['fail_range'][1]}) | {r['fail_first_120s']} | {r['recovery_s']} | {r['p99_ms']} | {r['same_zone_pct']} | {r['spot_pct']} | {r['usd']:.4f} |")
    calm = g.get(("normal", "inflight", None, None), {}).get("A", []); noise = max((r["fail_pct"] for r in calm), default=99) - min((r["fail_pct"] for r in calm), default=0)
    print(f"\nA/A noise (max - min of failed %, n={len(calm)}): {noise:.3f}")
    main_ = {s: g.get((s, "inflight", d, None), {}) for s, d in (("zone", 60), ("reclaim", None))}
    if all("B" in v and "A" in v for v in main_.values()):
        for s, v in main_.items():
            other = [o for o in main_ if o != s]; ok, why = verdict(v["A"], v["B"], noise); hurt = {o: worse(main_[o]["A"], main_[o]["B"]) for o in other}
            print(f"\n{s}: plan B {'ADOPTED' if ok and not any(hurt.values()) else 'NOT adopted'}\n  " + "\n  ".join(why + [f"worse elsewhere: {hurt}"]))
if __name__ == "__main__": main()
