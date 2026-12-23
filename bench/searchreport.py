#!/usr/bin/env python3
"""Tables and verdict for the stateful half (CRITERIA.md section 11). usage: searchreport.py [directory]"""
import glob, json, os, statistics as st, sys
MONTH = {"one": 60, "all": 1, "nospot": 1}; NEED = {"one": 3, "all": 3, "nospot": 3}; DAYS, TARGET, SHARE = 30, 99.95, .5

def load(d):
    out = {}
    for f in sorted(glob.glob(f"{d}/*-[0-9].json")): r = json.load(open(f)); out.setdefault(r.get("test") or os.path.basename(f).rsplit("-", 1)[0], []).append(r)
    return out
def verdict(runs):
    """The three conditions. None = cannot be judged because runs are missing or their load was not sent."""
    main = [r for t in MONTH for r in runs.get(t, [])]
    if any(len(runs.get(t, [])) < n for t, n in NEED.items()) or not all(r["load_ok"] for r in main): return {"writes": None, "searches": None, "on_demand": None, "ok": None}
    rps = main[0]["rps"]; budget = round(rps * 86400 * DAYS * (100 - TARGET) / 100, 3); used = {t: n * st.median(r["search"]["failed"] for r in runs[t]) for t, n in MONTH.items()}
    v = {"writes": all(r["lost"] == 0 for r in main), "searches": sum(used.values()) <= budget * SHARE,
         "on_demand": all(r["data_restarts"] == 0 and not r["data_left_cluster"] and (r["worst_10s_p99_ms"] or 9999) <= 1000 for t in ("all", "nospot") for r in runs[t])}
    return v | {"ok": all(v.values()), "budget": round(budget), "used": {t: round(u) for t, u in used.items()}, "used_pct": round(100 * sum(used.values()) / budget, 2), "acked": sum(r["acked"] for r in main), "lost": sum(r["lost"] for r in main)}
def span(rs, f):
    v = [f(r) for r in rs]; k = [x for x in v if x is not None]
    return "-" if not k else f"{st.median(k):g} ({min(k):g}~{max(k):g})" + (f", {len(v) - len(k)}회 없음" if len(k) < len(v) else "")
def table(runs):
    print("| 시험 | 횟수 | 조회 실패 | 실패율 % | 회수 뒤 최악 p99 ms | 색인 p99 ms | 색인→조회 지연 최대 ms | search replica 복구 초 | 새 노드(Spot/OD) | On-Demand CPU 코어 |\n|---|--:|--:|--:|--:|--:|--:|--:|--:|--:|")
    for t in ("one", "all", "nospot", "strict", "over"):
        rs = [r for r in runs.get(t, []) if "search" in r]
        if not rs: continue
        cap = "; ".join(f"{sum(n[2] == 'spot' for n in r['new_nodes'])}/{sum(n[2] == 'on-demand' for n in r['new_nodes'])}" for r in rs)
        print(f"| {t} | {len(rs)} | {span(rs, lambda r: r['search']['failed'])} | {span(rs, lambda r: r['search']['fail_pct'])} | {span(rs, lambda r: r['worst_10s_p99_ms'])} | {span(rs, lambda r: r['write']['p99_ms'])} | {span(rs, lambda r: r['lag_ms']['after_max'])} | {span(rs, lambda r: r['copies_back_s'])} | {cap} | {span(rs, lambda r: max(r['data_cores']['without_search_nodes'] or [0]) or None)} |")
if __name__ == "__main__":
    d = sys.argv[1] if len(sys.argv) > 1 else os.path.join(os.path.dirname(os.path.abspath(__file__)), "../measurements/search"); r = load(d); table(r); print(json.dumps(verdict(r), ensure_ascii=False))
