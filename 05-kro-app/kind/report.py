#!/usr/bin/env python3
"""The tables of ../README.md and of the article, from ../results/kind/*.json."""
import glob, json, os, sys
from collections import defaultdict
os.chdir(os.path.dirname(os.path.abspath(__file__)))
runs = defaultdict(list)
for f in sorted(glob.glob(f"{sys.argv[1] if len(sys.argv) > 1 else '../results/kind'}/*.json")): r = json.load(open(f)); r.get("void") or r.get("controller") or runs[r["case"], r["design"]].append(r)
j = lambda l: " · ".join("-" if x is None else f"{x:,}" if isinstance(x, int) else str(x) for x in l)
v = lambda e: "/".join("+".join(e[z]) for z in ("canary", "a", "b", "c"))
print("| 시험 | 설계 | 첫 새 Pod: canary, a, b, c (초) | AZ 하나씩 | 끝난 시각(초) | 끝의 버전 canary/a/b/c | AZ의 최소 Ready | 실패 / 요청 | 합격 |\n|---|---|---|---|---|---|---|---|---|")
for c in ("deploy", "good", "canary-bad", "late-bad", "kill", "replace", "lose", "reclaim"):
    for d in "ON":
        if not (l := runs.get((c, d))): continue
        ok = f"{sum(all(r['pass'].values()) for r in l)}/{len(l)}" if "pass" in l[0] else "-"
        if c == "deploy": print(f"| {c} | {d} | - | - | {j([r['seconds_to_ready'] for r in l])} | - | - | - | {ok} |"); continue
        print(f"| {c} | {d} | {'<br>'.join(', '.join(str(r['first_new_pod_s'].get(z, '-')) for z in ('canary', 'a', 'b', 'c')) for r in l)} | {j(['예' if r['one_zone_at_a_time'] else '아니오' if 'c' in r['first_new_pod_s'] else None for r in l])} | {j([r['done_s'] for r in l])} | {'<br>'.join(v(r['end']) for r in l)} | {j([min(r['min_ready_per_zone'].values()) for r in l])} | {'<br>'.join(f'''{sum(r['failed'].values()):,} / {sum(r['sent'].values()):,}''' for r in l)} | {ok} |")
print("\n회수 시험에서 임시 Deployment를 만든 횟수와 회수가 걸린 시간\n\n| 제어기 | 회차 | 만든 횟수 | 회수 중이던 시간(초) | AZ c의 최소 Ready |\n|---|---:|---|---:|---:|")
for f in sorted(glob.glob("../results/kind/N-reclaim-*.json")):
    r = json.load(open(f))
    if r.get("void"): continue
    on = r["reclaiming"]; print(f"| {'고치기 전' if r.get('controller') else '고친 뒤'} | {r['run']} | {', '.join(f'{k} {n}' for k, n in r['temporary_made'].items())} | {round(on[-1][0] - on[-2][0], 1)} | {r['min_ready_per_zone']['c']} |")
