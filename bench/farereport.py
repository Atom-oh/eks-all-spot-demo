#!/usr/bin/env python3
"""Tables and decisions of CRITERIA.md section 10 from measurements/fare. Only runs that are not void count.
usage: farereport.py [arms|strong|faults|kc|delay|stories|ledger|breakeven ...]   (default: all)"""
import collections, glob, json, os, statistics as st, sys
D = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "measurements", "fare")

def load(d=D): return [r | {"file": os.path.basename(f)[:-5]} for f in sorted(glob.glob(f"{d}/*.json")) for r in [json.load(open(f))] if "void" not in r and r["load_ok"]]
def fail(r): s = r["query"]["sent"] + r["book"]["sent"]; return 100 * (r["query"]["failed"] + r["book"]["failed"]) / s if s else None
def missed(r): return r["query"]["failed"] + r["book"]["failed"]
med = lambda v: st.median(v) if v else None
def better(new, old, share, points, need=3):
    """Lower median by at least `share` percent AND `points` percentage points, and lower in every pair. None = not enough runs."""
    if len(new) < need or len(old) < need: return None
    a, b = med(new), med(old); return b - a >= points - 1e-9 and b > 0 and (b - a) / b * 100 >= share - 1e-9 and all(x < y for x, y in zip(new, old))
def by_rep(rs, f): return [f(r) for r in sorted(rs, key=lambda r: r["rep"])]

def arms(R):
    S = {a: [r for r in R if r["scenario"] == "sale" and r["arm"] == a and r["story"] == "a" and not r["fault"] and "trial" not in r["file"]] for a in (1, 2, 3, 4)}
    F = {a: by_rep(v, fail) for a, v in S.items()}
    rumour = better(F[2], F[1], 30, 0.5); room = better(F[3], F[2], 30, 0.1)
    return S, F, {"rumour": rumour, "waiting_room": room, "arm": None if rumour is None or room is None else 3 if room and rumour else 2 if rumour else 1}

def ready_at(r, svc, t):
    """Ready Pods of a service in all zones, t seconds after the named time."""
    return sum(([n for x, n in v if x - 480 <= t] or [0])[-1] for s, v in r["ready"].items() if s.rsplit("-", 1)[0] == svc)
def strong(R):
    """Arm 5 (strong = 26 query Pods per zone) against arm 2 (15), with the rule that chose arm 2."""
    S = {a: [r for r in R if r["scenario"] == "sale" and r["arm"] == a and r["story"] == "a" and not r["fault"] and "trial" not in r["file"]] for a in (2, 5)}
    F = {a: by_rep(v, fail) for a, v in S.items()}
    return S, F, better(F[5], F[2], 30, 0.5)
def kc(R):
    """C against Karpenter's own behaviour, with and without free space."""
    P = {(l, room): [r for r in R if r["scenario"] == "reclaim" and r["label"] == l and not r["fault"] and r["room"] == room and r["temp_prefers"] == "on-demand" and r["file"].count("-q-") == 0] for l in "KC" for room in (False, True)}
    if any(len(v) < 3 for v in P.values()): return P, None
    F = {q: by_rep(v, fail) for q, v in P.items()}; L = {q: med([r["long"]["cut"] for r in v]) for q, v in P.items()}; T = {q: med([r["move"]["last_sigterm_s"] or 0 for r in v]) for q, v in P.items()}
    safe = all(med(F["C", x]) - med(F["K", x]) <= 0.1 for x in (False, True))
    gain = any(L["C", x] < L["K", x] or better(F["C", x], F["K", x], 30, 0.1) for x in (False, True))
    early = any(T["K", x] - T["C", x] >= 10 and T["K", x] and (T["K", x] - T["C", x]) / T["K", x] >= .3 for x in (False, True))
    return P, "better" if safe and gain else "worse" if not safe else "only more time to spare" if early else "no difference"

def delay(R):
    """30 s wins if it cuts fewer long requests when the guard is dead and costs nothing when it lives, else 60 s."""
    g = {(r["fault"], r["queue_delay_s"]): r for r in R if "-q-" in r["file"]}
    if len(g) < 4: return g, None
    dead, alive = [(g[f, 30], g[f, 60]) for f in ("guard-off", "")] if ("", 30) in g else [(g[f, 30], g[f, 60]) for f in ("guard-off", "three")]
    return g, 30 if dead[0]["long"]["cut"] < dead[1]["long"]["cut"] and fail(alive[0]) - fail(alive[1]) <= 0.1 and alive[0]["long"]["cut"] <= alive[1]["long"]["cut"] else 60

def ledger(R):
    t = collections.Counter()
    for r in R: t.update(r["ledger"]["bookings"])
    return {"runs": len(R), "violated": [r["file"] for r in R if not r["ledger"]["ok"]], **{q: t[q] for q in ("bookings", "confirmed", "sold_out", "cancelled", "lost", "flipped", "oversold_flights", "stock_mismatch_flights", "unresolved", "was_unknown", "unknown_but_confirmed")}}

def breakeven(saved, extra_true, extra_false, value):
    """Smallest probability p that the rumour is true for which p*saved*value >= p*extra_true + (1-p)*extra_false. None = never."""
    if saved * value <= extra_true: return None   # even a true rumour costs more than it saves
    g = saved * value - extra_true + extra_false
    return None if g <= 0 or extra_false / g > 1 else max(0.0, extra_false / g)

def row(*c): print("| " + " | ".join("-" if x is None else f"{x:.3f}" if isinstance(x, float) else str(x) for x in c) + " |")
def table(title, head, rows): print(f"\n### {title}\n"); row(*head); row(*["---"] * len(head)); [row(*r) for r in rows]
def sale_row(r): q, b = r["query"], r["book"]; return [r["file"], fail(r), q["fail_pct"], b["fail_pct"], q["fail_pct_first_120s"], q["recovery_s"], q["p99_ms"], b["p99_ms"], (r["waiting_room"] or {}) and max(w["max_s"] for w in r["waiting_room"].values()), r["extra_usd"], r["on_demand_nodes"], r["on_demand_gone_s"]]
SH = ["run", "failed %", "query %", "book %", "query first 120 s %", "recovery s", "query p99 ms", "book p99 ms", "longest wait s", "extra USD", "On-Demand nodes", "none left after s"]

def main(what):
    R = load(); all_ = not what
    if all_ or "arms" in what:
        S, F, d = arms(R); table("Ways to scale", SH, [sale_row(r) for a in S for r in S[a]]); print("\nmedian", {a: med(v) for a, v in F.items()}, "decision", d)
    if all_ or "faults" in what: table("Faults during the sale", SH, [sale_row(r) for r in R if r["scenario"] == "sale" and r["fault"]])
    if all_ or "stories" in what: table("Rumours", SH, [sale_row(r) for r in R if r["scenario"] == "sale" and r["story"] != "a"])
    if all_ or "kc" in what or "delay" in what:
        table("Spot nodes taken away at normal load", ["run", "failed %", "query %", "book %", "long cut / sent", "first SIGTERM s", "last SIGTERM s", "temporary Pods", "on", "ready after s"],
              [[r["file"], fail(r), r["query"]["fail_pct"], r["book"]["fail_pct"], r["long"] and f"{r['long']['cut']} / {r['long']['sent']}", *([m["first_sigterm_s"], m["last_sigterm_s"], m["temp_pods"], m["temp_on"], m["temp_ready_s"][-1] if m["temp_ready_s"] else None] if (m := r.get("move")) else [None] * 5)] for r in R if r["scenario"] == "reclaim"])
        print("\nagainst Karpenter alone:", kc(R)[1], "| queue delay:", delay(R)[1])
    if all_ or "strong" in what:
        S, F, d = strong(R)
        table("How much the strong level brings", ["file", "failed %", "query Pods 5 min before", "at the opening", "extra USD"], [[r["file"], fail(r), ready_at(r, "query", -300), ready_at(r, "query", 0), r["extra_usd"]] for a in S for r in S[a]] + [[r["file"], fail(r), ready_at(r, "query", -300), ready_at(r, "query", 0), r["extra_usd"]] for r in R if r["scenario"] == "sale" and r["arm"] == 5 and r["story"] == "d"])
        print("\nmedian", {a: med(v) if v else None for a, v in F.items()}, "26 better than 15:", d)
    if all_ or "breakeven" in what:
        S, F, d = arms(R); hoax = [r for r in R if r["scenario"] == "sale" and r["story"] == "d" and r["arm"] == d["arm"]]; a = d["arm"]
        if a and a > 1 and hoax:
            saved, t, f = med([missed(r) for r in S[1]]) - med([missed(r) for r in S[a]]), med([r["extra_usd"] for r in S[a]]) - med([r["extra_usd"] for r in S[1]]), med([r["extra_usd"] for r in hoax])
            table(f"Break-even: {saved:.0f} failures less, {t:.3f} USD more if true, {f:.3f} USD if not", ["USD per failed request", "smallest probability"], [[f"{v:g}", breakeven(saved, t, f, v)] for v in (1e-6, 1e-5, 1e-4, 1e-3, 1e-2, .1)])
    if all_ or "ledger" in what: print("\nledger", json.dumps(ledger(R)))
if __name__ == "__main__": main(sys.argv[1:])
