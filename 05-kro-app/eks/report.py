#!/usr/bin/env python3
"""The EKS tables of ../README.md and of the article, from ../results/eks/*.json."""
import glob, json, os, sys
os.chdir(os.path.dirname(os.path.abspath(__file__))); D = sys.argv[1] if len(sys.argv) > 1 else "../results/eks"
R = [json.load(open(f)) for f in sorted(glob.glob(f"{D}/*.json")) if not os.path.basename(f).startswith("account")]
print("| 시험 | 회차 | 첫 새 Pod: canary, a, b, c (초) | AZ 하나씩 | 끝난 시각(초) | 끝의 버전 canary/a/b/c | AZ의 최소 Ready | 실패 / 요청 | 원장 위반 | 합격 |\n|---|---:|---|---|---:|---|---:|---:|---|---|")
for c in ("deploy", "good", "canary-bad", "late-bad", "reclaim"):
    for r in (r for r in R if r["case"] == c):
        ok = "무효" if r.get("void") else "예" if all(r["pass"].values()) else "아니오: " + ", ".join(k for k, v in r["pass"].items() if not v)
        if c == "deploy": print(f"| {c} | {r['run']} | - | - | {r['seconds_to_ready']} | v1/v1/v1/v1 | - | - | - | {ok} |"); continue
        f = r["first_new_pod_s"]
        print(f"| {c} | {r['run']} | {', '.join(str(f.get(z, '-')) for z in ('canary', 'a', 'b', 'c'))} | {('예' if r['one_zone_at_a_time'] else '아니오') if 'c' in f else '-'} | {r['done_s']} | {'/'.join('+'.join(r['end'][z]) for z in ('canary', 'a', 'b', 'c'))} | {min(r['min_ready_per_zone'].values())} | {sum(r['failed'].values()):,} / {sum(r['sent'].values()):,} | {'없음' if r['ledger']['ok'] else '있음'} | {ok} |")
