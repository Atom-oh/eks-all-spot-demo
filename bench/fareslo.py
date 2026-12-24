#!/usr/bin/env python3
"""The month of CRITERIA.md section 9 for the fare application, in requests, for searches and bookings apart. usage: fareslo.py [arm, default 2]
Deployments were not measured, so the whole month is always "cannot tell"; what this adds up is the month without them."""
import glob, json, math, os, statistics as st, sys
H = os.path.dirname(os.path.abspath(__file__)); S = json.load(open(f"{H}/slo.json"))
RPS = {"query": 540, "book": 60}; SALE_S, NOCAP_S = 900, 300   # normal load of the whole site; what one sale and the no-capacity run cover
PASS = S["pass_share"]; SHARE = 1 - S["target_pct"] / 100
def after(d, svc, a, b): return sum(p / 100 * rps * 10 for t, p, _, rps in d[svc]["per_10s"] if a <= t < b)
def entry(svc): return RPS[svc] / S["zones"] * S["switch_s"]   # users of the dark zone until they are moved: calculated, not measured
def worst(d, svc): return max(v["failed"] for v in d[svc]["by_client"].values())   # users of the zone that lost most
def events(R, svc):
    """name -> (times a month, failures each, the same for the worst zone, runs, how). Medians. The zone run is a sale with an outage: all its failures count, which is too many rather than too few."""
    rec = [r for r in R if r["scenario"] == "reclaim" and r["label"] == "C" and not r["fault"] and r["queue_delay_s"] == 60 and not r["room"] and r.get("temp_prefers") == "on-demand"]
    one = lambda f: [r for r in R if r["scenario"] == "sale" and r["fault"] == f]
    z, n = one("zone"), one("three+nocap"); M = S["month"]
    if not (rec and z and n): sys.exit("runs are missing")
    return {"Spot reclaim, 3 nodes": (M["reclaim"], st.median(r[svc]["failed"] for r in rec), st.median(worst(r, svc) for r in rec), len(rec), "measured at normal load"),
            "zone outage": (M["zone"], st.median(r[svc]["failed"] for r in z), st.median(worst(r, svc) for r in z), len(z), "measured during a sale"),
            "entry of the dark zone": (M["zone"], entry(svc), entry(svc), 0, "calculated"),
            "no capacity for 30 minutes": (M["nocap"], 6 * st.median(after(r, svc, r["injection"]["at"] - 10, r["injection"]["at"] + NOCAP_S) for r in n), 6 * st.median(after(r, svc, r["injection"]["at"] - 10, r["injection"]["at"] + NOCAP_S) for r in n), len(n), "5 measured minutes x 6; no new node was needed in them")}
def per_sale(R, svc, arm):
    f = lambda a, story: [r for r in R if r["scenario"] == "sale" and r["arm"] == a and r["story"] == story and not r["fault"]]
    hit, miss = f(arm, "a"), f(2, "e")   # without a rumour the strong level is never reached, so the missed sales stand for arm 5 as well
    m = lambda g, rs: st.median(g(r) for r in rs); all_ = lambda r: r[svc]["failed"]; w = lambda r: worst(r, svc)
    return m(all_, hit), m(all_, miss), m(w, hit), m(w, miss), hit[0][svc]["sent"] - RPS[svc] * SALE_S, len(hit), len(miss)
def most(base, each, extra, normal):
    """The most sales a month that still fit into the pass share of the budget; every sale also brings its own requests. None: any number."""
    room = normal * SHARE * PASS - base; gain = extra * SHARE * PASS
    return -1 if room < 0 else None if each <= gain + 1e-6 else math.floor(room / (each - gain) + 1e-9)
def load(): return [d for p in glob.glob(f"{H}/../measurements/fare/*.json") if isinstance(d := json.load(open(p)), dict) and "scenario" in d and "void" not in d and "trial" not in p]
def main():
    arm = int(sys.argv[1]) if len(sys.argv) > 1 else 2; R = load(); D = S["days"] * 86400
    for svc in RPS:
        normal = RPS[svc] * D; E = events(R, svc); base, basew = sum(e[0] * e[1] for e in E.values()), sum(e[0] * e[2] for e in E.values()); hit, miss, hitw, missw, extra, a, b = per_sale(R, svc, arm)
        print(f"\n### {svc}: {normal:,} requests a month without sales, budget {normal * SHARE:,.0f}, pass at {normal * SHARE * PASS:,.0f}\n\n| event | per month | failures each | runs | how | failures a month |\n|---|--:|--:|--:|---|--:|")
        for q, (n, f, _, r, how) in E.items(): print(f"| {q} | {n} | {f:,.0f} | {r} | {how} | {n * f:,.0f} |")
        print(f"\nwithout sales and deployments: {base:,.0f} ({base / (normal * SHARE) * 100:.1f}% of the budget); users of the worst zone {basew:,.0f} of {normal * SHARE / 3:,.0f}\none sale of arm {arm}: {hit:,.0f} failures if the rumour is heard ({a} runs), {miss:,.0f} if not ({b} runs)")
        for p in (1, .5, 0):
            both = [most(base, p * hit + (1 - p) * miss, extra, normal), most(basew, p * hitw + (1 - p) * missw, extra / 3, normal / 3)]; m = min((x for x in both if x is not None), default=None)
            print(f"rumour heard with {p * 100:.0f}%: at most", "any number of" if m is None else m, "sales a month (all users, worst zone:", both, ")")
    print("\nfull month with 4 bad deployments: cannot tell (not measured)")
if __name__ == "__main__": main()
