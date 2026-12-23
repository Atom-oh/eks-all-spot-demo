#!/usr/bin/env python3
"""Does the measured loss of an assumed month fit into half of the error budget? The assumptions are in slo.json, the rule in CRITERIA.md section 9.
usage: slo.py [label, default A] ; one "minute" is one minute of requests at normal load."""
import glob, json, os, statistics as st, sys
H = os.path.dirname(os.path.abspath(__file__)); S = json.load(open(f"{H}/slo.json"))
ALL = S["normal_rps_per_zone"] * S["zones"] * 60; ONE = S["normal_rps_per_zone"] * 60
BUDGET = S["days"] * 1440 * (1 - S["target_pct"] / 100); LIMIT = BUDGET * S["pass_share"]

def minutes(d):
    """(loss of all users, loss of the users of the worst zone or None if the run did not record it) for one event."""
    by = d.get("by_client"); return d["failed"] / ALL, max(v["failed"] for v in by.values()) / ONE if by else None
def entry():
    """Users enter through their zone. When it goes dark they fail until they are moved. Calculated, not measured: our clients sit inside the zone."""
    m = S["switch_s"] / 60; return m / S["zones"], m
def month(runs):
    """runs: scenario -> list of results. Per zone, every local event is assumed to hit the same zone, which is the worst case."""
    rows, total, worst, missing = [], 0, 0, []
    for sc, n in S["month"].items():
        r = [minutes(d) for d in runs.get(sc, [])]
        if not r: missing.append(sc); rows.append((sc, n, 0, None, None, None)); continue
        a = st.median(x for x, _ in r); z = None if any(y is None for _, y in r) else st.median(y for _, y in r)
        if z is None: missing.append(f"{sc} by zone")
        total += n * a; worst += n * (z or 0); rows.append((sc, n, len(r), a, n * a, z and n * z if z else z))
    e = entry(); n = S["month"].get("zone", 0); rows.append(("entry of the dark zone (calculated)", n, 0, e[0], n * e[0], n * e[1])); total += n * e[0]; worst += n * e[1]
    return rows, total, worst, missing
def load(label):
    """The long runs (duration_s 1800) stand for zone and nocap when they exist, because the assumed events last that long."""
    out = {}
    for f in glob.glob(f"{H}/../measurements/eks/{label}-*.json"):
        d = json.load(open(f))
        if d["signals"] != ["inflight"] or d.get("delay_s", 60) != 60: continue
        out.setdefault(d["scenario"], []).append(d)
    for sc, r in out.items():
        long = [d for d in r if d.get("duration_s", 300) >= 1800]
        if long and sc in ("zone", "nocap"): out[sc] = long
    return out
def main():
    label = sys.argv[1] if len(sys.argv) > 1 else "A"; rows, total, worst, missing = month(load(label)); f = lambda x: "-" if x is None else f"{x:.3f}"
    print(f"budget {BUDGET:.1f} min, pass at {LIMIT:.1f} min\n\n| event | per month | runs | min each | min per month, all users | min per month, users of the worst zone |\n|---|--:|--:|--:|--:|--:|")
    for r in rows: print(f"| {r[0]} | {r[1]} | {r[2]} | {f(r[3])} | {f(r[4])} | {f(r[5])} |")
    print(f"\n{label}: all users {total:.2f} min, worst zone {worst:.2f} min; missing: {missing or 'nothing'} ->", "FAIL" if total > LIMIT or worst > LIMIT else "cannot tell" if missing else "fits")
if __name__ == "__main__": main()
