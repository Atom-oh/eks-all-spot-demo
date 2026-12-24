#!/usr/bin/env python3
"""Measurements of the stateful half (CRITERIA.md section 11).
  search.py prepare                                              index and base data
  search.py calibrate                                            how much the On-Demand nodes serve alone (X), kept in search_load.json
  search.py run --test one|all|nospot|strict|over --rep N        search nodes reclaimed under load
  search.py batch                                                all runs that are missing
Results: measurements/search/*.json, zone keys only. Needs scripts/lib.sh (lab_env)."""
import argparse, collections, concurrent.futures, datetime, json, os, re, sys, threading, time
from metrics import *
from run import AZ, E, ROOT, aws, items, k, log, prices, ready, sh
from fare import each, experiment
from usage import attach
NS = "search"; WRITES = 200; DOCS = 2_000_000; HERE = os.path.dirname(os.path.abspath(__file__)); OUT = f"{HERE}/../measurements/search"
STEPS = [100, 150, 200, 300, 400, 500, 650, 800, 1000, 1250, 1600, 2000, 2500, 3000, 4000, 5000]
TESTS = {"one": 3, "all": 3, "nospot": 3, "strict": 1, "over": 1}
PASS = sh("bash", "-c", f"kubectl get secret opensearch-admin -n {NS} -o jsonpath='{{.data.password}}' | base64 -d")

KEY = sh("bash", "-c", f"kubectl get secret control -n {NS} -o jsonpath='{{.data.key}}' | base64 -d")

def ask(path, method="GET", body=None, tries=6):
    """OpenSearch as admin, from inside an On-Demand node. The password goes through stdin, not through the command line."""
    script = 'read -r P; curl -s -m 20 --cacert config/tls/ca.crt -K <(printf "user = \\"admin:%s\\"" "$P") --resolve opensearch:9200:127.0.0.1 -X "$1" -H "content-type: application/json" "https://opensearch:9200$2" -d @-'
    for i in range(tries):
        for z in "abc":
            r = sh("kubectl", "--request-timeout=30s", "exec", "-i", "-n", NS, f"data-{z}-0", "--", "bash", "-c", script, "-", method, path, inp=PASS + "\n" + (json.dumps(body) if body is not None else ""), check=False, t=40)
            if r:
                try: return json.loads(r)
                except ValueError: pass
        time.sleep(1)
    raise RuntimeError("OpenSearch does not answer: " + path)
PODS = {}
def call(z, path, body=None, t=130):
    if z not in PODS: PODS[z] = next(p["metadata"]["name"] for p in items("pods", "-n", NS, "-l", f"app=load,client-zone={z}") if ready(p) and not p["metadata"].get("deletionTimestamp"))
    a = ["kubectl", f"--request-timeout={t}s"] + (["create", "--raw"] if body is not None else ["get", "--raw"]) + [f"/api/v1/namespaces/{NS}/pods/{PODS[z]}:9100/proxy{path}"]
    return json.loads(sh(*a, *(["-f", "-"] if body is not None else []), inp=json.dumps(body | {"key": KEY}) if body is not None else None, t=t + 5))
def load(rps, writes=WRITES): each(lambda z: call(z, "/plan", {"segments": [{"at": time.time(), "rps": rps / 3}] if rps else [], "writes": writes / 3}), "abc")
def shards(): return ask("/_cat/shards/offers?format=json&h=shard,prirep,state,node")
def complete(s, search=True): return len(s) == 9 and sum(x["state"] == "STARTED" for x in s) == (9 if search else 6) and (not search or len({x["node"] for x in s if x["prirep"] == "s"}) == 3)
def pool(types):
    p = json.loads(k("get", "nodepool", "search", "-o", "json")); r = p["spec"]["template"]["spec"]["requirements"]
    for x in r:
        if x["key"] == "karpenter.sh/capacity-type": x["values"] = types
    k("patch", "nodepool", "search", "--type=merge", "-p", json.dumps({"spec": {"template": {"spec": {"requirements": r}}, "disruption": {"budgets": [{"nodes": "1" if len(types) == 2 else "0"}]}}}))
def strict(on): ask("/_cluster/settings", "PUT", {"persistent": {"cluster.routing.search_replica.strict": on}})
def nodes(p="search"): return items("nodes", "-l", f"zonal.lab/pool={p}")
def lab(n, key): return n["metadata"]["labels"].get(key)
def window(per, a, b, kind): return merge([[x | {"server": {}} for x in d["seconds"].get(kind, []) if a <= x["t"] < b] for d in per])
def fetch(a, b): return each(lambda z: call(z, f"/result?from={int(a)}&to={int(b)}"), "abc")

def prepare():
    have = ask("/_cat/indices?format=json&h=index")
    if not any(x["index"] == "offers" for x in have): log(ask("/offers", "PUT", json.load(open(f"{ROOT}/search/index.json"))))
    n = ask("/offers/_count", "POST", {"query": {"term": {"run": "base"}}})["count"]
    if n < DOCS: log("loading", DOCS, "offers"); each(lambda z: call(z, "/fill", {"docs": DOCS // 3 + 1}, 1500), "abc")
    log("offers", ask("/offers/_refresh", "POST") and ask("/offers/_count", "POST", {"query": {"term": {"run": "base"}}})["count"]); ask("/offers/_forcemerge?max_num_segments=5", "POST")

def settle(limit=1500):
    """The same start for every run: three search nodes, all Spot, one copy of each shard on every one of them."""
    t0 = time.time(); since = None; told = 0
    while time.time() - t0 < limit:
        try:
            N = nodes(); why = []
            c = collections.Counter((AZ[lab(n, "topology.kubernetes.io/zone")], lab(n, "karpenter.sh/capacity-type"), ready(n) and not n["spec"].get("unschedulable") and not n["metadata"].get("deletionTimestamp")) for n in N)
            if c != {(z, "spot", True): 1 for z in "abc"}: why.append(f"nodes {dict(c)}")
            if not complete(shards()): why.append("shards")
            u = aws("sqs", "get-queue-url", "--queue-name", E["QUEUE"])["QueueUrl"]
            if aws("sqs", "get-queue-attributes", "--queue-url", u, "--attribute-names", "DelaySeconds")["Attributes"]["DelaySeconds"] != "60": sh("aws", "sqs", "set-queue-attributes", "--region", E["AWS_REGION"], "--queue-url", u, "--attributes", "DelaySeconds=60"); why.append("queue delay")
        except (RuntimeError, ValueError, KeyError) as e: why = ["no answer: " + str(e)[-90:]]
        if not why: since = since or time.time()
        else: since = None
        if since and time.time() - since >= 15: return log("settled after", round(time.time() - t0), "s")
        if why and time.time() - told > 60: told = time.time(); log("settling:", "; ".join(why)[:220])
        time.sleep(4)
    raise SystemExit("did not settle: " + "; ".join(why))

def whole(N): return sorted(AZ[lab(n, "topology.kubernetes.io/zone")] for n in N if ready(n) and not n["spec"].get("unschedulable") and not n["metadata"].get("deletionTimestamp")) == ["a", "b", "c"]
def taken(events, hit, a, b):
    """Notices AWS gave us on its own between a and b: seconds after a, for claims of search nodes that this run did not hit."""
    t = {e["involvedObject"]["name"]: datetime.datetime.fromisoformat((e.get("eventTime") or e.get("firstTimestamp") or e["metadata"]["creationTimestamp"]).replace("Z", "+00:00")).timestamp() for e in events if e.get("reason") == "SpotInterrupted" and e["involvedObject"]["kind"] == "NodeClaim"}
    return sorted(round(x - a, 1) for n, x in t.items() if n.startswith("search-") and n not in hit and a <= x < b)

def changes(seen, i, t0):
    """[seconds after t0, value] each time column i changes."""
    out = []
    for x in seen:
        if not out or out[-1][1] != x[i]: out.append([round(x[0] - t0, 1), x[i]])
    return out
def same(rows):
    """Whether every shard has one primary, one write replica and one search replica, all started and with as many documents."""
    by = collections.defaultdict(list)
    for x in rows: by[x["shard"]].append(x)
    return bool(by) and all(sorted(x["prirep"] for x in v) == ["p", "r", "s"] and all(x["state"] == "STARTED" and x["docs"] is not None for x in v) and len({x["docs"] for x in v}) == 1 for v in by.values())
def copies(limit=120):
    """After the load: refresh, wait for the copies to catch up, then documents and node of all nine, and what tells whether a primary or write replica ever moved."""
    t = time.time(); ask("/offers/_refresh", "POST")
    while True:
        rows = ask("/_cat/shards/offers?format=json&h=shard,prirep,state,docs,node"); ok = same(rows)
        if ok or time.time() - t > limit: break
        time.sleep(3)
    where = lambda n: "-".join((n or "none").split("-")[:2])
    terms = ask("/_cluster/state/metadata/offers?filter_path=metadata.indices.offers.primary_terms")["metadata"]["indices"]["offers"]["primary_terms"]
    rec = [x for x in ask("/_cat/recovery/offers?format=json&h=shard,start_time,target_node") if x["target_node"].startswith("data-")]
    return {"same_docs": ok, "after_s": round(time.time() - t, 1), "utc": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), "copies": sorted([x["shard"], x["prirep"], x["state"], x["docs"], where(x["node"])] for x in rows), "primary_terms": terms, "data_copies_recovered_at": sorted([x["shard"], where(x["target_node"]), x["start_time"]] for x in rec)}

class Watch(threading.Thread):
    """Every two seconds: nodes and Pods. In between: shard copies, members and CPU time as OpenSearch reports them."""
    def __init__(s): super().__init__(daemon=True); s.on, s.nodes, s.pods, s.shards, s.members, s.cpu = True, {}, {}, [], [], collections.defaultdict(list)
    def run(s):
        t = threading.Thread(target=s.inside, daemon=True); t.start()
        while s.on:
            t = time.time()
            try:
                for n in nodes():
                    x = s.nodes.setdefault(n["metadata"]["name"], {"seen": t, "cap": lab(n, "karpenter.sh/capacity-type"), "type": lab(n, "node.kubernetes.io/instance-type"), "zone": AZ[lab(n, "topology.kubernetes.io/zone")]}); x["last"] = t
                    if ready(n): x.setdefault("ready", t)
                    if any(q["key"] == "karpenter.sh/disrupted" for q in n["spec"].get("taints", [])): x.setdefault("drain", t)
                for p in items("pods", "-n", NS, "-l", "app=opensearch"):
                    x = s.pods.setdefault(p["metadata"]["name"], {"seen": t, "role": p["metadata"]["labels"]["role"], "zone": p["metadata"]["labels"]["zone-key"]}); x["last"] = t; x["restarts"] = sum(c["restartCount"] for c in p["status"].get("containerStatuses", []))
                    if p["spec"].get("nodeName"): x["node"] = p["spec"]["nodeName"]
                    if ready(p): x.setdefault("ready", t)
                    if p["metadata"].get("deletionTimestamp"): x.setdefault("told", t)
            except (RuntimeError, ValueError, KeyError): pass
            time.sleep(max(.1, 2 - (time.time() - t)))
    def inside(s):
        while s.on:
            t = time.time()
            try:
                a, b = each(lambda f: f(), (shards, lambda: ask("/_nodes/stats/process,jvm?filter_path=nodes.*.name,nodes.*.process.cpu.total_in_millis,nodes.*.jvm.mem.heap_used_percent")["nodes"])); t = time.time()
                v = (sum(x["prirep"] == "s" and x["state"] == "STARTED" for x in a), sum(x["prirep"] != "s" and x["state"] == "STARTED" for x in a))
                if not s.shards or s.shards[-1][1:] != v: s.shards.append((t, *v))
                m = sorted(x["name"] for x in b.values()); s.members.append((t, [x for x in m if x.startswith("data-")]))
                for x in b.values(): s.cpu[x["name"]].append((t, x["process"]["cpu"]["total_in_millis"], x["jvm"]["mem"]["heap_used_percent"]))
            except (RuntimeError, ValueError, KeyError): pass
            time.sleep(max(.1, 3 - (time.time() - t)))
    def cores(s, a, b, role):
        out = []
        for n, v in s.cpu.items():
            w = [x for x in v if a <= x[0] <= b]
            if n.startswith(role) and len(w) > 1: out.append((w[-1][1] - w[0][1]) / 1000 / (w[-1][0] - w[0][0]))
        return [round(x, 2) for x in sorted(out)]

def brief(per, a, b, kind):
    w = window(per, a, b, kind); B = per[0]["bounds"]
    return {"sent": sum(x["sent"] for x in w), "failed": sum(map(failed, w)), "fail_pct": fail_pct(w), "p50_ms": quantile(w, B, .5), "p99_ms": quantile(w, B), "codes": dict(sum((collections.Counter(x["codes"]) for x in w), collections.Counter()))}

def calibrate():
    """Search nodes away, then step up until it hurts. The rule is in CRITERIA.md: no failure and p99 <= 500 ms for 60 s."""
    settle(); base = json.loads(k("get", "deploy", "search-a", "-n", NS, "-o", "json")); assert base["spec"]["replicas"] == 1
    each(lambda z: k("scale", "deploy", f"search-{z}", "-n", NS, "--replicas=0"), "abc"); each(lambda z: call(z, "/run", {"id": f"cal{int(time.time())}"}), "abc"); w = Watch(); w.start(); rows, X = [], None
    try:
        while not complete(shards(), False) or any(x["state"] == "STARTED" and x["prirep"] == "s" for x in shards()): time.sleep(3)
        load(50); time.sleep(20)
        for r in STEPS:
            load(r); a = time.time() + 3; time.sleep(64); b = a + 60; q, wr = (brief(fetch(a, b), a, b, i) for i in ("search", "write")); rows.append({"rps": r, "search": q, "write": wr, "data_cores": w.cores(a, b, "data-")}); log(rows[-1])
            if q["failed"] or (q["p99_ms"] or 9999) > 500: break
            X = r
    finally: load(0, 0); w.on = False; each(lambda z: k("scale", "deploy", f"search-{z}", "-n", NS, "--replicas=1"), "abc")
    if not X: raise SystemExit("not even the lowest step")
    os.makedirs(OUT, exist_ok=True); json.dump({"x_rps": X, "main_rps": round(.6 * X), "over_rps": round(1.2 * X), "steps": rows}, open(f"{OUT}/load.json", "w"), indent=1); log("X", X)

def run(a):
    L = json.load(open(f"{OUT}/load.json")); rps = L["over_rps" if a.test == "over" else "main_rps"]; D = 480; log("run", vars(a), rps, "rps"); pool(["spot", "on-demand"]); strict(False); settle()
    early = 0
    while True:   # AWS takes Spot nodes too. Before the notice of a run that only means: start again, with nothing seen yet.
        each(lambda z: call(z, "/run", {"id": f"{int(time.time())}"}), "abc"); load(rps); strict(a.test == "strict"); w = Watch(); w.start(); time.sleep(80)
        if whole(nodes()): break
        load(0, 0); strict(False); w.on = False; early += 1; log("a search node went away before the notice", early)
        if early == 5: raise SystemExit("five starts without three search nodes")
        settle()
    per = fetch(time.time() - 63, time.time() - 3); calm = brief(per, 0, 9e12, "search")
    if a.test == "over" and calm["failed"]: load(0, 0); w.on = False; save(a, {"not_measured": "this load already fails with all search nodes", "before": calm, "rps": rps}); return
    N = [n for n in nodes() if ready(n)]; hit = [n for n in N if a.test != "one" or AZ[lab(n, "topology.kubernetes.io/zone")] == "abc"[(a.rep - 1) % 3]]
    sh("aws", "ec2", "create-tags", "--region", E["AWS_REGION"], "--resources", *[n["spec"]["providerID"].split("/")[-1] for n in hit], "--tags", "Key=zonal-lab-fault,Value=reclaim")
    try:
        if a.test == "nospot": pool(["on-demand"])
        _, t0 = experiment(E["SEARCH_FIS"]); log("notice for", len(hit), "nodes"); time.sleep(max(0, t0 + D + 5 - time.time()))
    finally: load(0, 0); strict(False); pool(["spot", "on-demand"])
    time.sleep(5); w.on = False; per = fetch(t0 - 60, t0 + D); proof = each(lambda z: call(z, "/verify", {}), "abc"); names = {n["metadata"]["name"] for n in hit}; rel = lambda t: round(t - t0, 1) if t else None
    new = [x for n, x in w.nodes.items() if x["seen"] > t0]; newp = [x for x in w.pods.values() if x["role"] == "search" and x["seen"] > t0]; oldp = [x for x in w.pods.values() if x["role"] == "search" and x.get("node") in names and x["seen"] <= t0 + 1]
    full = next((t for t, s, _ in reversed(w.shards) if s < 3), None); after = [x[0] for x in w.shards if full and x[0] > full and x[1] == 3]; loss = [t for t, s, _ in w.shards if t > t0 and s < 3]
    lag = sorted((t - t0, v) for d in per for t, v in d["lag_ms"]); series = []
    for x in range(-60, D, 10):
        q, wr = (brief(per, t0 + x, t0 + x + 10, i) for i in ("search", "write")); l = [v for t, v in lag if x <= t < x + 10]; series.append([x, q["fail_pct"], q["p50_ms"], q["p99_ms"], wr["fail_pct"], wr["p99_ms"], max(l) if l else None])
    gone = {n for t, m in w.members if t >= t0 for n in ("data-a-0", "data-b-0", "data-c-0") if n not in m}
    out = {"test": a.test, "rep": a.rep, "utc": time.strftime("%Y-%m-%dT%H:%MZ", time.gmtime(t0)), "rps": rps, "writes_per_s": WRITES, "nodes_hit": len(hit), "strict": a.test == "strict",
           "search": brief(per, t0, t0 + D, "search"), "write": brief(per, t0, t0 + D, "write"), "before": {i: brief(per, t0 - 60, t0, i) for i in ("search", "write")}, "worst_10s_p99_ms": max((x[3] or 9999 for x in series if x[0] >= 0), default=None),
           "lag_ms": {"before_max": max((v for t, v in lag if t < 0), default=None), "after_max": max((v for t, v in lag if t >= 0), default=None)}, "per_10s": series,
           "acked": sum(p["acked"] for p in proof), "lost": sum(p["lost"] for p in proof), "found_by_search": sum(p["found_by_search"] for p in proof), "examples": [x for p in proof for x in p["examples"]],
           "drain_s": rel(min((x["drain"] for x in w.nodes.values() if x.get("drain", 0) > t0), default=None)), "new_nodes": sorted([rel(x["seen"]), rel(x.get("ready")), x["cap"], x["type"], x["zone"]] for x in new), "new_pods_ready_s": sorted(rel(x["ready"]) for x in newp if x.get("ready")), "old_pods_told_s": sorted(rel(x["told"]) for x in oldp if x.get("told")),
           "search_copies": [[rel(t), s] for t, s, _ in w.shards], "copies_lost_s": rel(loss[0]) if loss else None, "copies_back_s": rel(after[0]) if after else None, "back_within_notice": bool(after and after[0] - t0 <= 120),
           "data_cores": {"before": w.cores(t0 - 60, t0, "data-"), "without_search_nodes": w.cores(loss[0], after[0], "data-") if loss and after else None}, "search_cores_before": w.cores(t0 - 60, t0, "search-"),
           "data_restarts": sum(x.get("restarts", 0) for x in w.pods.values() if x["role"] == "data"), "data_left_cluster": sorted(gone)}
    out["early_starts"] = early; out["real_interruptions_s"] = taken(items("events", "-n", "default"), {o["name"] for n in hit for o in n["metadata"].get("ownerReferences", [])}, t0, t0 + D)
    out["primary_and_write_copies"] = changes(w.shards, 2, t0); out["after"] = copies()
    if not out["after"]["same_docs"]: log("COPIES DIFFER", out["after"])
    sent = out["search"]["sent"]; out["load_ok"] = sent >= .99 * rps * D and out["write"]["sent"] >= .99 * WRITES * D
    attach(out, NS, t0 - 60, t0 + D); save(a, out)
    if not out["load_ok"]: raise SystemExit("VOID: the load was not sent")
def path(t, i): return f"{OUT}/{t}-{i}.json"
def save(a, out):
    os.makedirs(OUT, exist_ok=True); json.dump(out, open(path(a.test, a.rep), "w"), separators=(",", ":")); log("done", a.test, a.rep, {q: out.get(q) for q in ("search", "write", "acked", "lost", "worst_10s_p99_ms", "copies_lost_s", "copies_back_s", "new_nodes", "data_cores", "data_restarts", "data_left_cluster", "not_measured")})
    if out.get("lost"): log("WRITES LOST"); sys.exit(3)

def batch():
    from account import gate
    from farebatch import spent
    todo = [(t, i) for i in (1, 2, 3) for t in ("one", "all", "nospot")] + [("strict", 1), ("over", 1)]
    for t, i in todo:
        for attempt in (1, 2):
            if os.path.exists(path(t, i)) and json.load(open(path(t, i))).get("load_ok", True): break
            usd = spent(); log("COST", usd, "NEXT", t, i)
            if usd > float(E.get("STOP_USD", 150)): sys.exit(f"COST LIMIT at {usd}")
            began = time.time()
            try: run(argparse.Namespace(test=t, rep=i))
            except (SystemExit, RuntimeError, StopIteration) as e:
                if getattr(e, "code", 0) == 3: raise
                log("VOID", t, i, attempt, str(e)[:200]); load(0, 0); strict(False); pool(["spot", "on-demand"])
            gate(began)
        else:
            if not os.path.exists(path(t, i)): sys.exit(f"giving up at {t} {i}")
    log("SEARCH DONE")
if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter); s = p.add_subparsers(dest="what", required=True)
    for n in ("prepare", "calibrate", "batch"): s.add_parser(n)
    q = s.add_parser("run"); q.add_argument("--test", choices=list(TESTS), required=True); q.add_argument("--rep", type=int, default=1)
    a = p.parse_args(); {"prepare": prepare, "calibrate": calibrate, "batch": batch}.get(a.what, lambda: run(a))()
