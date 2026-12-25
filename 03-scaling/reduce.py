#!/usr/bin/env python3
"""The raw readings of measure_search.py ($WORK/scaling/search-*.json) -> results/search-*.json: new nodes are n1, n2, n3; no addresses.
All times are seconds after the load went up. usage: reduce.py [NAME ...]"""
import collections, glob, json, os, statistics, sys
H = os.path.dirname(os.path.abspath(__file__)); W = f"{os.environ['WORK']}/scaling"
def quantile(h, B, q):
    n, c = sum(h), 0
    for i, v in enumerate(h):
        c += v
        if n and c >= q * n: return B[i] if i < len(B) else None
def answers(per, a, b, kind="search"):
    w = [s for d in per for s in d["seconds"].get(kind) or [] if a <= s["t"] < b]; h = [sum(x) for x in zip(*(s["hist"] for s in w))]; c = sum((collections.Counter(s["codes"]) for s in w), collections.Counter()); n = sum(s["sent"] for s in w)
    return {"sent": n, "failed": n - c["200"], "success_pct": round(100 * c["200"] / n, 4) if n else None, "codes": dict(c), "p50_ms": quantile(h, per[0]["bounds"], .5), "p99_ms": quantile(h, per[0]["bounds"], .99)}
def reduce(name):
    r = json.load(open(f"{W}/{name}.json")); t0, t1, t2 = r["t0"], r["t1"], r["t2"]; rel = lambda t: round(t - t0, 1) if t else None
    R = collections.defaultdict(list)
    for x in r["probe"]:
        if x["body"]: R[x["what"]].append(((x["t0_ms"] + x["t1_ms"]) / 2000, x["body"]))
    miss = collections.Counter(x["what"] for x in r["probe"] if not x["body"]); slow = {w: round(max(x["t1_ms"] - x["t0_ms"] for x in r["probe"] if x["what"] == w)) for w in R}
    name_of = {i: n["name"] for _, b in R["nodes"] for i, n in b["nodes"].items()}; new = sorted((n for n in r["pods"] if n not in r["old"]), key=lambda n: r["pods"][n]["seen"]); tag = {n: f"n{i + 1}" for i, n in enumerate(new)}
    # shard queries per node, cumulative. A node that is new to the list starts at zero.
    Q = [(t, {name_of.get(x["routing"].get("node")): 0 for s in b["indices"]["offers"]["shards"].values() for x in s} | dict(sum((collections.Counter({name_of.get(x["routing"].get("node")): x["search"]["query_total"]}) for s in b["indices"]["offers"]["shards"].values() for x in s), collections.Counter())),
          dict(sum((collections.Counter({name_of.get(x["routing"].get("node")): x["search"]["query_current"]}) for s in b["indices"]["offers"]["shards"].values() for x in s), collections.Counter()))) for t, b in R["queries"] if b.get("indices")]
    first = lambda seq, f: next((t for t, b in seq if f(b)), None); nodes = {}
    for n in new:
        p = r["pods"][n]; m = r["nodes"].get(p.get("node"), {}); mine = lambda b, st: sum(x["node"] == n and x["state"] == st for x in b); cpu = r["cpu"].get(n, [])
        st = first(R["shards"], lambda b: mine(b, "STARTED")); win = lambda seq, a, b: [x for x in seq if a <= x[0] / 1000 <= b]
        thr = lambda a, b: (lambda c: round(100 * (c[-1][3] - c[0][3]) / max(1, c[-1][2] - c[0][2]), 1) if len(c) > 1 else None)(win(cpu, a, b)); core = lambda a, b: (lambda c: round((c[-1][1] - c[0][1]) / 1000 / (c[-1][0] - c[0][0]), 2) if len(c) > 1 else None)(win(cpu, a, b))
        pool = [(t, x["thread_pool"]["search"]) for t, b in R["nodes"] for x in b["nodes"].values() if x["name"] == n and "thread_pool" in x]
        nodes[tag[n]] = {"type": m.get("type"), "capacity": m.get("capacity"), "zone": p["zone"], "pod_wanted": rel(p["seen"]), "node_seen": rel(m.get("seen")), "node_ready": rel(m.get("ready")), "pod_ready": rel(p.get("ready")), "in_cluster": rel(first(R["nodes"], lambda b: any(x["name"] == n for x in b["nodes"].values()))),
            "copy_starting": rel(first(R["shards"], lambda b: mine(b, "INITIALIZING"))), "first_copy_started": rel(st), "all_copies_started": rel(first(R["shards"], lambda b: mine(b, "STARTED") == 3)), "first_query": rel(next((t for t, q, c in Q if q.get(n, 0) > 0 or c.get(n, 0) > 0), None)),
            "ars_known": {w[4:]: rel(first(R[w], lambda b: any(name_of.get(i) == n and "rank" in x for v in b["nodes"].values() for i, x in v.get("adaptive_selection", {}).items()))) for w in R if w.startswith("ars:")}, "gone": rel(p.get("gone")),
            "first_60s": {"cores": core(st, st + 60), "throttled_pct": thr(st, st + 60), "queue_max": max((x["queue"] for t, x in pool if st <= t <= st + 60), default=None), "active_max": max((x["active"] for t, x in pool if st <= t <= st + 60), default=None)} if st else None, "start_to_copy": {"cores": core(st - 40, st), "throttled_pct": thr(st - 40, st)} if st else None,
            "later": {"cores": core(st + 70, t1), "throttled_pct": thr(st + 70, t1), "queue_max": max((x["queue"] for t, x in pool if st + 70 <= t <= t1), default=None)} if st else None}
    # Searches each entry node has sent to a node and not got back. An entry node that has not heard of the node yet counts as zero.
    hand = {w: [(t, {name_of.get(i): x.get("outgoing_searches", 0) for v in b["nodes"].values() for i, x in v.get("adaptive_selection", {}).items()}) for t, b in R[w]] for w in R if w.startswith("ars:")}
    def waiting(n, t): return sum((max((x for x in v if x[0] <= t), key=lambda x: x[0], default=(0, {}))[1]).get(n, 0) for v in hand.values())
    share = []   # per reading, new nodes: part of the shard queries that finished; part that was sent (finished + growth of what waits); what would be even over all started copies
    for (ta, qa, _), (tb, qb, cb) in zip(Q, Q[1:]):
        d = {n: max(0, qb[n] - qa.get(n, 0)) for n in qb if n}; g = {n: max(0, d[n] + waiting(n, tb) - waiting(n, ta)) for n in d}; rows = min(R["shards"], key=lambda x: abs(x[0] - tb))[1]; c = collections.Counter(x["node"] for x in rows if x["state"] == "STARTED")
        if sum(d.values()) and sum(g.values()): share.append([rel(tb), *({tag[n]: round(100 * v.get(n, 0) / sum(v.values()), 1) for n in new if c.get(n)} for v in (d, g, c)), {tag[n]: waiting(n, tb) for n in new if c.get(n)}])
    j = min((x["first_copy_started"] for x in nodes.values() if x["first_copy_started"]), default=None); done = max((x["all_copies_started"] or 9e9 for x in nodes.values()), default=9e9); q = [x["first_query"] for x in nodes.values()]
    sec = [[t, a["sent"], a["failed"], a["p99_ms"]] for t in range(-60, t2 - t0) for a in [answers(r["load"], t0 + t, t0 + t + 1)]]; L = lambda a, b: answers(r["load"], t0 + a, t0 + b)
    o = {"kind": "search", "case": r["case"], "rep": r["rep"], "rps": [r["low"], r["high"]], "load_down_s": t1 - t0, "new_nodes": nodes, "ready_s": max(q) if len(q) == 3 and all(q) else None, "all_copies_s": done if done < 9e9 else None, "warm": r["warm"], "wanted": {n: [[rel(t), v] for t, v in w] for n, w in r["want"].items() if n.startswith("search-")},
         "calm": answers(r["load"], t0 - 60, t0), "growing": answers(r["load"], t0, t1), "before_first_copy": L(0, int(j)) if j else None, "joining": L(int(j) - 2, int(min(done, t1 - t0 - 60)) + 30) if j else None, "with_six": L(int(done) + 30, t1 - t0) if done < 9e9 else None, "shrinking": answers(r["load"], t1, t2), "writes": answers(r["load"], t0, t2, "write"),
         "bad_seconds": [[t, n, f] for t, n, f, _ in sec if f], "per_second": sec, "share_pct": [x for x in share if j and j - 3 <= x[0] <= (done if done < 9e9 else j) + 60], "waiting_at_entry_max": {tag[n]: max((waiting(n, t) for v in hand.values() for t, _ in v), default=None) for n in new},
         "probe": {"missed": dict(miss), "slowest_ms": slow}}
    json.dump(o, open(f"{H}/results/{name}.json", "w"), separators=(",", ":"))
    g = o["growing"]; print(name, "ready", o["ready_s"], "copies", o["all_copies_s"], "growing", g["failed"], g["success_pct"], "joining", o["joining"] and (o["joining"]["failed"], o["joining"]["p99_ms"]), "shrinking", o["shrinking"]["failed"], o["shrinking"]["success_pct"], {n: (x["node_ready"], x["pod_ready"], x["first_copy_started"], x["first_60s"]) for n, x in nodes.items()})
if __name__ == "__main__":
    for n in sys.argv[1:] or sorted(os.path.basename(p)[:-5] for p in glob.glob(f"{W}/search-*-?.json")): reduce(n)
