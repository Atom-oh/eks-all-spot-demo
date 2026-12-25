#!/usr/bin/env python3
"""OpenSearch: three search nodes become six under load and three again (CRITERIA.md D).
measure_search.py prepare | capacity | overhead RPS | load LOW HIGH | sizes
load runs the cases default, noars and warm three times each. The raw readings stay in $WORK/scaling, reduce.py makes results/*.json."""
import signal as sig, statistics, subprocess
from lib import *
from search import ask
NS, TYPE = "search", "r6g.large"; CASES = ["default", "noars", "warm"]; ZONES = "abc"
def put(index, s): ask(f"/{index}/_settings", "PUT", {"index": s})
def cluster(s): ask("/_cluster/settings", "PUT", {"persistent": s})
def rows(index="offers"): return ask(f"/_cat/shards/{index}?format=json&h=shard,prirep,state,node")
def send(rps, writes=200): both(lambda z: call(NS, f"app=load,client-zone={z}", "/plan", {"segments": [{"at": time.time(), "rps": rps / 3}] if rps else [], "writes": writes / 3}), ZONES)
def fetch(a, b): return both(lambda z: call(NS, f"app=load,client-zone={z}", f"/result?from={int(a)}&to={int(b)}", t=90), ZONES)
def probe(path, body, t=60): return call(NS, "app=load,client-zone=probe", path, body, t)
def pause(n):   # replicas per zone, by hand; None gives the Deployments back to KEDA
    for z in ZONES: k("annotate", "scaledobject", f"search-{z}", "-n", NS, "--overwrite", f"autoscaling.keda.sh/paused-replicas={n}" if n is not None else "autoscaling.keda.sh/paused-replicas-")
def fixed():
    """Search nodes of one type and On-Demand: AWS takes none away in a run. An empty node goes after a minute, so every run gets new ones."""
    r = json.loads(k("get", "nodepool", "search", "-o", "json"))["spec"]["template"]["spec"]["requirements"]; r = [x for x in r if x["key"] in ("kubernetes.io/arch",)] + [{"key": "karpenter.sh/capacity-type", "operator": "In", "values": ["on-demand"]}, {"key": "node.kubernetes.io/instance-type", "operator": "In", "values": [TYPE]}]
    k("patch", "nodepool", "search", "--type=merge", "-p", json.dumps({"spec": {"template": {"spec": {"requirements": r}}, "disruption": {"consolidationPolicy": "WhenEmpty", "consolidateAfter": "1m", "budgets": [{"nodes": "3"}]}}}))
def settle(per_zone, limit=900):
    """per_zone search Pods in every zone, each on a node of its own, every one with a started copy of all three shards."""
    t, told, want = time.time(), 0, 3 * per_zone
    while time.time() - t < limit:
        why = []
        try:
            p = alive(NS, "app=opensearch,role=search"); n = [x for x in items("nodes", "-l", "zonal.lab/pool=search") if ready(x)]; s = [x for x in rows() if x["prirep"] == "s"]
            if len(p) != want or len(items("pods", "-n", NS, "-l", "app=opensearch,role=search")) != want: why.append(f"{len(p)} Pods")
            if len(n) != want or {x["metadata"]["labels"]["node.kubernetes.io/instance-type"] for x in n} != {TYPE}: why.append(f"{len(n)} nodes")
            if len(s) != 3 * want or any(x["state"] != "STARTED" for x in s): why.append(f"{sum(x['state'] == 'STARTED' for x in s)} of {len(s)} copies")
        except (RuntimeError, ValueError, KeyError) as e: why.append(str(e)[-80:])
        if not why: return log("settled after", round(time.time() - t), "s")
        if time.time() - told > 60: told = time.time(); log("settling:", "; ".join(why))
        time.sleep(4)
    raise SystemExit("did not settle")
def restore(*_): put("offers", {"routing.allocation.include._name": None}); cluster({"cluster.routing.use_adaptive_replica_selection": None}); send(0, 0); pause(1)

def prepare():
    fixed(); pause(1); put("offers", {"auto_expand_search_replicas": "0-all"})
    if not any(x["index"] == "warm" for x in ask("/_cat/indices?format=json&h=index")):   # small, with a copy on every search node from the start
        d = json.load(open(f"{HERE}/../search/index.json")); d["settings"] |= {"index.auto_expand_search_replicas": "0-all"}; ask("/warm", "PUT", d)
        log(ask("/_reindex?wait_for_completion=true&refresh=true&timeout=5m", "POST", {"max_docs": 60000, "source": {"index": "offers"}, "dest": {"index": "warm"}}, tries=1).get("created"))
    settle(1); log(ask("/_cat/indices/offers,warm?format=json&h=index,docs.count,pri.store.size,pri,rep"))
def capacity(step=45):
    """The highest load with less than 0.1 % failures and p99 up to 500 ms, with three and with six search nodes, and who is busy then."""
    out = {}
    for per in (1, 2):
        pause(per); settle(per); send(300); time.sleep(60); out[3 * per] = []
        for rps in (300, 450, 600, 800, 1000, 1200, 1400, 1700, 2000):
            send(rps); time.sleep(6); a = int(time.time()) + 1; c0 = cores(); time.sleep(step); c1 = cores(); b = a + step; time.sleep(3); q = answers(fetch(a, b), a, b); u = busy(c0, c1); out[3 * per].append({"rps": rps, "search": q, "data_cores": u[0], "search_cores": u[1]}); log(3 * per, rps, q["fail_pct"], q["p99_ms"], u)
            if q["fail_pct"] > 1 or (q["p99_ms"] or 9999) > 1000: break
        send(0, 0); time.sleep(20)
    save("search-capacity", {"kind": "capacity", "type": TYPE, "utc": stamp(time.time()), "nodes": out}); pause(1)
def cores(): return {x["name"]: (time.time(), x["process"]["cpu"]["total_in_millis"]) for x in ask("/_nodes/stats/process?filter_path=nodes.*.name,nodes.*.process.cpu.total_in_millis")["nodes"].values()}
def busy(a, b): f = lambda r: sorted(round((b[n][1] - a[n][1]) / 1000 / (b[n][0] - a[n][0]), 2) for n in b if n in a and n.startswith(r)); return f("data-"), f("search-")
def answers(per, a, b, kind="search"):
    w = [s for d in per for s in d["seconds"].get(kind) or [] if int(a) <= s["t"] < int(b)]; B = per[0]["bounds"]; h = [sum(x) for x in zip(*(s["hist"] for s in w))]; codes = sum((collections.Counter(s["codes"]) for s in w), collections.Counter()); sent = sum(s["sent"] for s in w)
    return {"sent": sent, "failed": sent - codes["200"], "fail_pct": round(100 * (sent - codes["200"]) / sent, 4) if sent else None, "codes": dict(codes), "p50_ms": quantile(h, B, .5), "p99_ms": quantile(h, B, .99)}

class Throttle(threading.Thread):
    """cpu.stat of every search container once a second. OpenSearch only knows the files of cgroup v1, and Bottlerocket has v2."""
    def __init__(s): super().__init__(daemon=True); s.on, s.got, s.run_, s.procs = True, collections.defaultdict(list), set(), []
    def run(s):
        while s.on:
            try:
                for p in items("pods", "-n", NS, "-l", "app=opensearch,role=search"):
                    n = p["metadata"]["name"]
                    if n not in s.run_ and any(c.get("state", {}).get("running") for c in p["status"].get("containerStatuses", [])): s.run_.add(n); threading.Thread(target=s.follow, args=(n,), daemon=True).start()
            except (RuntimeError, ValueError, KeyError): pass
            time.sleep(2)
        for q in s.procs: q.kill()
    def follow(s, n):
        q = subprocess.Popen(["kubectl", "exec", "-n", NS, n, "--", "bash", "-c", 'while :; do echo $(date +%s%3N) $(cat /sys/fs/cgroup/cpu.stat); sleep 1; done'], stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True); s.procs.append(q)
        for line in q.stdout:
            f = line.split(); d = dict(zip(f[1::2], f[2::2])); s.got[n].append([int(f[0]), *(int(d.get(x, 0)) for x in ("usage_usec", "nr_periods", "nr_throttled", "throttled_usec"))])
def warm_up(w, old, t0):
    """The case warm: new nodes get copies of the small index only. They answer 30 s of queries there, then they get the copies of offers."""
    while time.time() - t0 < 500:
        s = [x for x in rows("warm") if x["prirep"] == "s" and x["state"] == "STARTED"]; new = [n for n, c in collections.Counter(x["node"] for x in s).items() if n not in old and c == 3]
        if len(new) == 3: break
        time.sleep(2)
    else: raise RuntimeError("no new nodes to warm")
    a = time.time(); r = probe("/warm", {"nodes": new, "seconds": 30}, 60); b = time.time(); put("offers", {"routing.allocation.include._name": None, "number_of_search_replicas": 6}); return {"from_s": rel(a, t0), "to_s": rel(b, t0), "queries": sum(x["sent"] for x in r), "failed": sum(x["failed"] for x in r), "first_ms": sorted(x["first_ms"] for x in r), "last_ms": sorted(x["last_ms"] for x in r)}
def run(case, rep, low, high):
    n = f"search-{case}-{rep}"; pause(1); cluster({"cluster.routing.use_adaptive_replica_selection": False if case == "noars" else None}); put("offers", {"routing.allocation.include._name": None} | ({"auto_expand_search_replicas": "false", "number_of_search_replicas": 3} if case == "warm" else {"auto_expand_search_replicas": "0-all"}))
    settle(1); both(lambda z: call(NS, f"app=load,client-zone={z}", "/run", {"id": f"{int(time.time())}"}), ZONES); old = {p["metadata"]["name"] for p in alive(NS, "app=opensearch,role=search")}
    if case == "warm": put("offers", {"routing.allocation.include._name": ",".join(["data-*", *sorted(old)])})   # or OpenSearch moves copies to a new node before it is warm
    w, nd, th = Pods(NS, "app=opensearch,role=search"), Nodes("search"), Throttle(); probe("/start", {}); send(low)
    for x in (w, nd, th): x.start()
    ts = time.time(); time.sleep(90); pause(None); send(high); t0 = int(time.time()); log("load up", case, rep); warmed = err = done = None
    try:
        if case == "warm": warmed = warm_up(w, old, t0)
        while time.time() - t0 < 720 and not (done and time.time() - done > 120):
            s = [x for x in rows() if x["prirep"] == "s"]
            if len(s) == 18 and all(x["state"] == "STARTED" for x in s): done = done or time.time()
            time.sleep(3)
        log("six nodes" if done else "NOT SIX NODES", rel(done, t0)); send(low); t1 = int(time.time())
        while time.time() - t1 < 420:
            if len(items("pods", "-n", NS, "-l", "app=opensearch,role=search")) == 3: break
            if case == "warm" and len(alive(NS, "app=opensearch,role=search")) <= 3: put("offers", {"number_of_search_replicas": 3})
            time.sleep(3)
        time.sleep(30)
    finally: t2 = int(time.time()); send(0, 0); probe("/stop", {}); w.on = nd.on = th.on = False
    logs(n, w); time.sleep(3); keep(n, {"case": case, "rep": rep, "low": low, "high": high, "start": ts, "t0": t0, "t1": t1, "t2": t2, "done": done, "warm": warmed, "old": sorted(old), "want": w.want, "pods": w.pods, "nodes": nd.nodes, "cpu": th.got, "load": fetch(ts, t2), "probe": probe("/dump", {}, 170)})
    a = answers(fetch(t0, t1), t0, t1); log(n, "growing", a["fail_pct"], a["codes"], a["p99_ms"], "shrinking", answers(fetch(t1, t2), t1, t2)["codes"])
def overhead(rps, step=60):
    """Does reading the cluster every second slow the queries down? The same load, three minutes with the probe and three without, in turns."""
    pause(1); settle(1); send(rps); time.sleep(40); out = []
    try:
        for i in range(6):
            on = i % 2 == 1; probe("/start" if on else "/stop", {}); time.sleep(5); a = int(time.time()) + 1; time.sleep(step + 4); out.append({"probe": on} | answers(fetch(a, a + step), a, a + step)); log(out[-1])
    finally: probe("/stop", {}); send(0, 0)
    save("search-overhead", {"kind": "overhead", "rps": rps, "utc": stamp(time.time()), "minutes": out})
def logs(n, w):
    for p in w.pods:
        o = sh("kubectl", "logs", "-n", NS, p, check=False, t=30)
        if o: open(f"{PRIVATE}/{n}-{p}.log", "w").write(o)
def sizes():
    """How long until every one of three search nodes has all copies, for three sizes. No search load: this is the copying alone."""
    pause(1); settle(1); put("offers", {"auto_expand_search_replicas": "false", "number_of_search_replicas": 0}); out = load("search-sizes") if have("search-sizes") else {"kind": "sizes", "type": TYPE, "utc": stamp(time.time()), "runs": []}
    try:
        for name, times in (("offers", 0), ("size-m", 1), ("size-l", 5)):
            if name != "offers" and not any(x["index"] == name for x in ask("/_cat/indices?format=json&h=index")): grow(name, times)
            put(name, {"auto_expand_search_replicas": "false", "number_of_search_replicas": 0}); b = int(ask(f"/_cat/indices/{name}?format=json&bytes=b&h=pri.store.size")[0]["pri.store.size"]); docs = ask(f"/{name}/_count")["count"]
            for rep in range(1, 4):
                if any((x["index"], x["rep"]) == (name, rep) for x in out["runs"]): continue
                while any(x["prirep"] == "s" for x in rows(name)): time.sleep(1)
                time.sleep(5); t = time.time(); put(name, {"auto_expand_search_replicas": "0-all"})
                while True:
                    s = [x for x in rows(name) if x["prirep"] == "s"]
                    if len(s) == 9 and all(x["state"] == "STARTED" for x in s): break
                    if time.time() - t > 1500: raise SystemExit("copies did not start")
                    time.sleep(1)
                out["runs"].append({"index": name, "docs": docs, "bytes_per_node": b, "rep": rep, "ready_s": round(time.time() - t, 1)}); log(out["runs"][-1]); save("search-sizes", out); put(name, {"auto_expand_search_replicas": "false", "number_of_search_replicas": 0})
    finally: put("offers", {"auto_expand_search_replicas": "0-all"})
NOTE = "ctx._id = null; StringBuilder b = new StringBuilder(); for (int i = 0; i < 80; i++) { b.append(Long.toString((long) (Math.random() * 1.0E18), 36)); } ctx._source.note = b.toString()"   # about 1 KB that does not compress
def grow(name, times):
    d = json.load(open(f"{HERE}/../search/index.json")); d["settings"] |= {"number_of_search_replicas": 0, "refresh_interval": "30s"}; ask(f"/{name}", "PUT", d); t = time.time()
    for i in range(times):   # the same offers under new ids, with a note that keeps its size on the disk
        j = ask("/_reindex?wait_for_completion=false&slices=3", "POST", {"source": {"index": "offers", "size": 5000}, "dest": {"index": name}, "script": {"source": NOTE}}, tries=1)["task"]
        while not (r := ask(f"/_tasks/{j}"))["completed"]: time.sleep(5)
        if r["response"]["failures"]: raise SystemExit(str(r["response"]["failures"])[:300])
        log(name, i + 1, "of", times, round(time.time() - t), "s")
    ask(f"/{name}/_forcemerge?max_num_segments=5&wait_for_completion=false", "POST"); time.sleep(20)
    while any(x.get("merges.current", "0") != "0" for x in ask(f"/_cat/indices/{name}?format=json&h=merges.current")): time.sleep(5)
    ask(f"/{name}/_refresh", "POST")
if __name__ == "__main__":
    a = sys.argv[1:]
    if a[0] == "overhead": overhead(float(a[1]))
    elif a[0] != "load": {"prepare": prepare, "capacity": capacity, "sizes": sizes}[a[0]]()
    else:
        def stop(*_): restore(); os._exit(1)
        sig.signal(sig.SIGTERM, stop)   # the watch on the account may end this: nothing may stay switched off then
        try:
            for rep in (1, 2, 3):
                for c in CASES[rep - 1:] + CASES[:rep - 1]:   # another order every time
                    if not os.path.exists(f"{PRIVATE}/search-{c}-{rep}.json"): run(c, rep, float(a[1]), float(a[2]))
        finally: restore()
