#!/usr/bin/env python3
"""The tables of ../README.md and of the article, from ../results/kind/*.json. Nothing is typed in by hand."""
import glob, json, os
from collections import defaultdict
os.chdir(os.path.dirname(os.path.abspath(__file__)))
runs = defaultdict(list)
for f in sorted(glob.glob("../results/kind/*-*.json")): r = json.load(open(f)); runs[r["case"], r["controller"]].append(r)
ORDER = ["none", "leader", "both", "crash", "late-start", "delete", "leader-long"]
j = lambda l: " · ".join("-" if x is None else f"{x:,}" if isinstance(x, int) else str(x) for x in l)
print("| 시험 | 제어기 | 초과 축출 | 가장 적은 Ready | 이어받은 시각(초) | 마지막 종료 시작(초) | 끝난 상태(초) | 실패: 새 자리 전 | 실패: 새 자리 뒤 | 요청 | 합격 |\n|---|---|---|---|---|---|---|---|---|---|---|")
for c in ORDER:
    for g in "GP":
        l = runs.get((c, g))
        if not l: continue
        early = [sum(n for t, n in r["failed_by_second"] if t < r["second_node_opened_s"]) for r in l]
        ok = "-" if g == "G" else f"{sum(all(r['pass'].values()) for r in l)}/{len(l)}"
        print(f"| {c} | {g} | {j([r['over_evicted'] for r in l])} | {j([r['min_ready'] for r in l])} | {j([r['takeover_s'] for r in l])} | {j([r['termination_started_s'][-1] for r in l])} | {j([r['end_state_s'] for r in l])} | {j(early)} | {j([r['failed'] - e for r, e in zip(l, early)])} | {j([r['requests'] for r in l])} | {ok} |")
for (c, g), l in runs.items():      # is the load even when requests fail although there are enough Pods?
    for r in l:
        bad = {t for t, n in r["failed_by_second"] if n and t > r["second_node_opened_s"] + 12}
        for name, pick in (("failing", lambda t: int(t) in bad), ("quiet", lambda t: int(t) not in bad and t > r["second_node_opened_s"] + 12)):
            x = [sorted(v.values(), reverse=True) for t, v in r.get("inflight_by_pod", []) if pick(t) and len(v) == 9]
            if x: print(f"{g} {c} {r['run']} {name}: {len(x)} samples, mean inflight by rank of Pod {[round(sum(y[i] for y in x) / len(x), 1) for i in range(9)]}")
