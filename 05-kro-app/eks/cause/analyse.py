#!/usr/bin/env python3
"""analyse.py RAW OUT: one small file per run without addresses, node names or account, and the tables of the README.
All times are seconds after the notice. The rules are in the last part of ../../CRITERIA.md."""
import bisect, collections, datetime, glob, json, os, sys
WHO = {"system:serviceaccount:kro:": "kro", "system:serviceaccount:fare:guard": "reclaim-policy", "system:serviceaccount:karpenter:": "karpenter", "system:serviceaccount:argo-rollouts:": "argo-rollouts",
       "system:serviceaccount:keda:": "keda", "system:serviceaccount:kube-system:": "kubernetes", "system:kube-": "kubernetes", "system:node:": "kubelet"}
def who(u): return next((v for q, v in WHO.items() if u.startswith(q)), "operator")
def iso(t): return datetime.datetime.fromisoformat(t.replace("Z", "+00:00")).timestamp()
def leaving(p): return p["metadata"].get("deletionTimestamp")

def kind(x):
    """Which candidate one failed request fits. x: code, flags, ms, leaving_s (how long its Pod had been asked to stop, None = it was not)."""
    broken = {"UF", "UC", "URX", "UR", "LR"} & set(x["flags"].split(","))
    if x["leaving_s"] is not None: return "D" if broken and x["leaving_s"] >= 10 else "C"
    if x["off_list_s"] is not None and x["off_list_s"] > 1: return "G"
    if x["code"] == 503 and x["why"] == "via_upstream": return "full"     # the application itself said no: its queue was full
    if "UT" in x["flags"] or x["code"] == 504 or x["ms"] >= 1000: return "E"
    if "UH" in x["flags"]: return "nobody"
    return "other"

def one(d):
    L = lambda n: json.load(open(f"{d}/{n}.json")); m = L("meta"); f = m["fault"]; n0 = f.get("at") or m["t0"]; rel = lambda t: round(t - n0, 2); chosen = set(f.get("chosen", [])); az = m["zones"]
    secs = sorted(L("probe"), key=lambda s: s["t"]); at = [s["t"] for s in secs]; term, first_off, evicted = {}, {}, []
    for t, _, p in L("pods"):
        if leaving(p): term.setdefault(p["metadata"]["name"], iso(leaving(p)) - (p["metadata"].get("deletionGracePeriodSeconds") or 0))
    for t, e, s in L("slices"):
        for x in s.get("endpoints") or []:
            if not x["conditions"].get("ready") and t >= term.get((x.get("targetRef") or {}).get("name"), 9e9):   # not the seconds before it was ready for the first time
                first_off.setdefault(x["targetRef"]["name"], t)
    moves, was = [], {}   # when a Pod came on and went off the list of endpoints
    for t, e, s in L("slices"):
        now = {} if e == "DELETED" else {(x.get("targetRef") or {}).get("name"): bool(x["conditions"].get("ready")) for x in s.get("endpoints") or []}
        old = was.get(s["metadata"]["name"], {}); was[s["metadata"]["name"]] = now
        moves += [[rel(t), n, "on" if now.get(n) else "off"] for n in sorted(filter(None, {*now, *old})) if bool(now.get(n)) != bool(old.get(n)) and -120 <= rel(t) <= 180]
    made, deleted = collections.Counter(), collections.Counter()
    audit = L("audit") if os.path.exists(f"{d}/audit.json") else []; info = {p["n"]: p for s in secs for p in s["pods"]}
    for a in audit:
        r, name = a["ref"], a["ref"].get("name") or a["name"] or ""
        if a["code"] and a["code"] >= 300: continue
        if r["resource"] == "deployments" and name.endswith("-temp") and not r.get("subresource"):
            if a["verb"] == "create": made[f"{name} by {who(a['user'])}"] += 1
            if a["verb"] == "delete": deleted[f"{name} by {who(a['user'])}"] += 1
        if r["resource"] == "pods" and r.get("namespace") == "fare" and (r.get("subresource") == "eviction" or a["verb"] == "delete" and who(a["user"]) != "kubelet" and name in info):
            term[name] = min(term.get(name, 9e9), iso(a["t"]))
            if name in info: evicted.append([rel(iso(a["t"])), "evict" if r.get("subresource") else "delete", name, who(a["user"]), info[name]["o"] in chosen])
    def pod_at(ip, t):
        for s in reversed(secs[:bisect.bisect_right(at, t) + 1]):
            for p in s["pods"]:
                if p["ip"] == ip: return p
    bad, retried = [], collections.Counter()
    for z, xs in L("failures").items():
        for x in xs:
            if not x.get("service"): continue   # a connection to DynamoDB, not a request
            t = iso(x["start"]); code = int(x.get("code") or 0); p = pod_at((x.get("to") or "").split(":")[0], t)
            if code == 200: retried[x.get("flags") or "-"] += 1; continue
            b = {"t": rel(t), "ms": x.get("ms") or 0, "client": z, "service": (x.get("service") or "").split(".")[0], "code": code, "flags": (x.get("flags") or "-"), "why": (x.get("why") or "")[:80], "attempts": x.get("attempts"),
                 "pod": p and p["n"], "pod_zone": p and (p["z"] or "canary"), "role": p and p["r"], "ready": p and p["rd"], "on_noticed_node": p and p["o"] in chosen,
                 "leaving_s": round(t - term[p["n"]], 2) if p and p["n"] in term and term[p["n"]] <= t else None, "off_list_s": round(t - first_off[p["n"]], 2) if p and p["n"] in first_off and first_off[p["n"]] <= t else None}
            b["fits"] = kind(b); bad.append(b)
    bad.sort(key=lambda b: b["t"]); sec, prev = [], {}
    for s in secs:
        t = rel(s["t"]); row = {"t": t, "ready": {}, "pods": {}}
        for z in "abc":
            q = [p for p in s["pods"] if p["z"] == z and p["s"] == "query"]; row["ready"][z] = sum(p["rd"] and not p["lv"] for p in q)
            row["ready"][z + "-temp"] = sum(p["rd"] and not p["lv"] and p["r"] == "temp" for p in q)
        for p in s["pods"]:
            a = prev.get(p["n"]); g = lambda key, by=1: None if not a or p[key] < 0 or a[1][key] < 0 else round((p[key] - a[1][key]) / by / (s["t"] - a[0]), 3)
            row["pods"][p["n"]] = [int(p["q"]), g("ok"), g("shed"), g("cpu", 1e6), "leaving" if p["lv"] else "ready" if p["rd"] else "starting"]; prev[p["n"]] = (s["t"], p)
        if -20 <= t <= 130: sec.append(row)
    start = next((s for s in reversed(secs) if s["t"] <= n0), secs[0]); place = {z: {"query": sum(p["o"] in chosen and p["s"] == "query" and p["z"] == z and p["r"] != "canary" for p in start["pods"]), "query_all": sum(p["s"] == "query" and p["z"] == z and p["rd"] and not p["lv"] for p in start["pods"]),
                 "book": sum(p["o"] in chosen and p["s"] == "book" and p["z"] == z for p in start["pods"])} for z in "abc"}
    client = L("client"); sent = {q: sum(x["sent"] for z in client.values() for x in z.get(q, [])) for q in ("query", "book")}; codes = {q: collections.Counter() for q in sent}
    for z in client.values():
        for q in sent:
            for x in z.get(q, []): codes[q].update(x["codes"])
    q = [b for b in bad if b["service"] == "query" and 0 <= b["t"] <= 120]; ten = max((sum(y["t"] - x["t"] <= 10 for y in q[i:]) for i, x in enumerate(q)), default=0)
    lost = sum(v for c, v in codes["query"].items() if c != "200"); low = {}
    limit = 35 if m["arm"] == "deadline" else 55
    for z in "abc":
        w = [r["ready"][z] for r in sec if limit - 2 <= r["t"] <= limit + 12]; low[z] = {"ready_at_deadline": next((r["ready"][z] for r in reversed(sec) if r["t"] <= limit - 1), None), "fewest_in_12s": min(w, default=None), "failed": sum(b["client"] == z for b in q)}
    left = [[v for n, v in r["pods"].items() if "query-" in n] for r in sec if limit <= r["t"] <= limit + 45]   # every query Pod, the canary too: 540 requests/s need 5.4 of them
    every = {"fewest_ready": min((sum(v[4] == "ready" for v in x) for x in left), default=None), "longest_queue": int(max((v[0] for x in left for v in x), default=0)), "refused_by_the_app": 0}
    for n in {p["n"] for s in secs for p in s["pods"] if p["s"] == "query"}:   # the counter of each Pod; one that was not there at the notice started from 0
        v = [(rel(s["t"]), p["shed"]) for s in secs for p in s["pods"] if p["n"] == n and p["shed"] >= 0 and rel(s["t"]) <= 120]
        if v: every["refused_by_the_app"] += int(v[-1][1] - max((x for t, x in v if t <= 0), default=0))
    kar = [[rel(iso(x["time"])), x["message"][:60]] for x in L("karpenter") if any(w in x["message"] for w in ("interruption message", "tainted node", "disrupting node", "deleted node"))]
    b_old = [term[p["n"]] for p in info.values() if p["z"] == "b" and p["r"] == "main" and p["v"] == "v1" and p["n"] in term]; mid = bool(f.get("at")) and f["b_begins"] <= f["at"] <= max(b_old, default=0)
    # the text of an error can hold instance ids: it stays in the raw folder
    expected = 600 * (int(m["stop"] - 3) - int(m["t0"])); void = ("the reclaim itself failed" if f.get("error") else None) or (None if sum(sent.values()) >= .99 * expected else "load") or (None if mid else "the notice was not in the middle of zone b")
    return {"arm": m["arm"], "run": m["run"], "place": m["place"], "void": void, "notice_after_b_begins": f.get("at") and round(f["at"] - f["b_begins"], 1), "killed": f.get("killed_at") and rel(f["killed_at"]), "deadline_s": limit, "finished_s": m["done"] and rel(m["done"]), "phase": m["phase"],
            "pods_on_chosen_nodes": place, "sent": sent, "codes": {q: dict(c) for q, c in codes.items()}, "query_failed_after_notice": len(q), "first_failure": q[0]["t"] if q else None, "last_failure": q[-1]["t"] if q else None, "in_ten_seconds": ten, "reproduced": len(q) >= 20,
            "fits": dict(collections.Counter(b["fits"] for b in q)), "zones": low, "all_zones": every, "temporary_made": dict(made), "temporary_deleted": dict(deleted), "evictions": sorted(evicted), "karpenter": kar, "endpoints": moves, "retried_and_answered": dict(retried), "ledger_ok": m["ledger"]["ok"], "failures": bad, "seconds": sec}

def table(R):
    out = ["| 순서 | 조건 | 회차 | 고른 노드의 조회 Pod a/b/c | 조회 실패 / 보낸 조회 | 예매 실패 | 실패 시각(통지 뒤, 초) | 503 거절 / 그 밖 | 마감 뒤 가장 적은 Ready 조회 Pod a/b/c | 세 AZ와 canary를 합쳐 가장 적을 때 | 임시 Deployment 생성 | kro가 지운 수 | 재현 |", "|---:|---|---:|---|---:|---:|---|---|---|---:|---:|---:|---|"]
    for r in sorted(R, key=lambda r: r["place"]):
        bad = lambda q: sum(v for c, v in r["codes"][q].items() if c != "200"); full = r["fits"].get("full", 0)
        out.append(f"| {r['place']} | {r['arm']} | {r['run']} | {'/'.join(str(r['pods_on_chosen_nodes'][z]['query']) for z in 'abc')} | {bad('query'):,} / {r['sent']['query']:,} | {bad('book')} | {'-' if r['first_failure'] is None else '%.1f~%.1f' % (r['first_failure'], r['last_failure'])} | {full} / {r['query_failed_after_notice'] - full} | {'/'.join(str(r['zones'][z]['fewest_in_12s']) for z in 'abc')} | {r['all_zones']['fewest_ready']} | {sum(r['temporary_made'].values()):,} | {sum(v for q, v in r['temporary_deleted'].items() if q.endswith('by kro')):,} | {'무효' if r['void'] else '예' if r['reproduced'] else '아니오'} |")
    return "\n".join(out)
if __name__ == "__main__":
    raw, out = sys.argv[1:3]; os.makedirs(out, exist_ok=True)
    for d in sorted(glob.glob(f"{raw}/*/meta.json")): r = one(os.path.dirname(d)); json.dump(r, open(f"{out}/{r['arm']}-{r['run']}.json", "w"), ensure_ascii=False, separators=(",", ":"))
    print(table([json.load(open(p)) for p in glob.glob(f"{out}/*-*.json") if not os.path.basename(p).startswith("account")]))
