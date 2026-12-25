"""What the measurements of part 3 share: control of the clients, latency from histograms, a watch on Deployments and Pods."""
import collections, concurrent.futures, json, os, sys, threading, time
HERE = os.path.dirname(os.path.abspath(__file__)); sys.path.insert(0, f"{HERE}/../bench")
from run import E, aws, items, k, log, prom, ready, sh
OUT, PRIVATE = f"{HERE}/results", f"{E['WORK']}/scaling"; os.makedirs(OUT, exist_ok=True); os.makedirs(PRIVATE, exist_ok=True)
KEYS = {}
def key(ns):
    if ns not in KEYS: KEYS[ns] = sh("bash", "-c", f"kubectl get secret control -n {ns} -o jsonpath='{{.data.key}}' | base64 -d")
    return KEYS[ns]
def pod(ns, sel): return next(p["metadata"]["name"] for p in items("pods", "-n", ns, "-l", sel) if ready(p) and not p["metadata"].get("deletionTimestamp"))
def call(ns, sel, path, body=None, t=60):
    u = f"/api/v1/namespaces/{ns}/pods/{pod(ns, sel)}:9100/proxy{path}"; a = ("create", "--raw", u, "-f", "-") if body is not None else ("get", "--raw", u)
    return json.loads(sh("kubectl", f"--request-timeout={t}s", *a, inp=json.dumps(body | {"key": key(ns)}) if body is not None else None, t=t + 5))
def rate(app, rps, seconds): return call("scaling", f"app={app}", "/rate", {"rps": rps, "seconds": seconds})
def result(app, a, b): return call("scaling", f"app={app}", f"/result?from={int(a)}&to={int(b)}")
def both(f, xs):
    with concurrent.futures.ThreadPoolExecutor(16) as p: return list(p.map(f, xs))

def quantile(hist, bounds, q):
    """Upper edge of the bucket that holds the q-th success: at most 10 % too high, never too low."""
    n = sum(hist); c = 0
    if not n: return None
    for i, v in enumerate(hist):
        c += v
        if c >= q * n: return bounds[i] if i < len(bounds) else None
def brief(secs, bounds, a, b, slow=500):
    """Everything sent in [a, b), and who answered. bad = failed or slower than about `slow` ms, as a user would see it."""
    w = [s for s in secs if int(a) <= s["t"] < int(b)]; h = [sum(x) for x in zip(*(s["hist"] for s in w))]
    codes = sum((collections.Counter(s["codes"]) for s in w), collections.Counter()); by = sum((collections.Counter(s["by"]) for s in w), collections.Counter())
    sent = sum(s["sent"] for s in w); good = sum(v for i, v in enumerate(h) if i < len(bounds) and bounds[i] <= slow); pct = lambda n: round(100 * n / sent, 3) if sent else None
    return {"sent": sent, "failed": sent - codes["200"], "fail_pct": pct(sent - codes["200"]), "bad": sent - good, "bad_pct": pct(sent - good), "codes": dict(codes), "p50_ms": quantile(h, bounds, .5), "p99_ms": quantile(h, bounds, .99)}, by
def series(secs, bounds, t0, a, b, step=5):
    out = []
    for x in range(a, b, step):
        q, _ = brief(secs, bounds, t0 + x, t0 + x + step); out.append([x, q["sent"], q["failed"], q["bad"], q["p50_ms"], q["p99_ms"]])
    return out

class Pods(threading.Thread):
    """Once a second: wanted replicas of the Deployments and, for every Pod, when it was first seen, on a node, Ready, told to stop and gone."""
    def __init__(s, ns, sel): super().__init__(daemon=True); s.ns, s.sel, s.on, s.want, s.pods = ns, sel, True, collections.defaultdict(list), {}
    def run(s):
        while s.on:
            t = time.time()
            try:
                for d in items("deploy", "-n", s.ns):
                    n, r = d["metadata"]["name"], d["spec"].get("replicas", 0)
                    if not s.want[n] or s.want[n][-1][1] != r: s.want[n].append((t, r))
                seen = set()
                for p in items("pods", "-n", s.ns, "-l", s.sel):
                    n = p["metadata"]["name"]; seen.add(n); x = s.pods.setdefault(n, {"app": p["metadata"]["labels"].get("app"), "zone": p["metadata"]["labels"].get("zone-key"), "seen": t})
                    if p["spec"].get("nodeName"): x["node"] = p["spec"]["nodeName"]; x.setdefault("bound", t)
                    if ready(p): x.setdefault("ready", t)
                    if p["metadata"].get("deletionTimestamp"): x.setdefault("told", t)
                for n, x in s.pods.items():
                    if n not in seen: x.setdefault("gone", t)
            except (RuntimeError, ValueError, KeyError): pass
            time.sleep(max(.05, 1 - (time.time() - t)))
def alive(ns, sel): return [p for p in items("pods", "-n", ns, "-l", sel) if ready(p) and not p["metadata"].get("deletionTimestamp")]
def age(p): return time.time() - __import__("datetime").datetime.fromisoformat(p["status"]["startTime"].replace("Z", "+00:00")).timestamp()
def rel(t, t0): return round(t - t0, 1) if t else None
def save(name, o): json.dump(o, open(f"{OUT}/{name}.json", "w"), separators=(",", ":"))
def have(name): return os.path.exists(f"{OUT}/{name}.json")
def load(name): return json.load(open(f"{OUT}/{name}.json"))
def keep(name, o): json.dump(o, open(f"{PRIVATE}/{name}.json", "w"))
def stamp(t): return time.strftime("%Y-%m-%dT%H:%MZ", time.gmtime(t))
class Nodes(threading.Thread):
    """Every two seconds: the nodes of one pool."""
    def __init__(s, pool): super().__init__(daemon=True); s.pool, s.on, s.nodes = pool, True, {}
    def run(s):
        while s.on:
            t = time.time()
            try:
                seen = set()
                for n in items("nodes", "-l", f"zonal.lab/pool={s.pool}"):
                    l = n["metadata"]["labels"]; m = n["metadata"]["name"]; seen.add(m); x = s.nodes.setdefault(m, {"seen": t, "type": l.get("node.kubernetes.io/instance-type"), "capacity": l.get("karpenter.sh/capacity-type"), "zone": l.get("topology.kubernetes.io/zone", "?")[-1]})
                    if ready(n): x.setdefault("ready", t)
                for m, x in s.nodes.items():
                    if m not in seen: x.setdefault("gone", t)
            except (RuntimeError, ValueError, KeyError): pass
            time.sleep(max(.05, 2 - (time.time() - t)))
