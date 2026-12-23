"""The definitions of CRITERIA.md section 3 as code. Input: per-second records of the load clients."""

def merge(per_client):
    out = {}
    for secs in per_client:
        for s in secs:
            m = out.setdefault(s["t"], {"t": s["t"], "sent": 0, "codes": {}, "hist": [0] * len(s["hist"]), "server": {}})
            m["sent"] += s["sent"]
            for k in ("codes", "server"):
                for q, n in s[k].items(): m[k][q] = m[k].get(q, 0) + n
            m["hist"] = [a + b for a, b in zip(m["hist"], s["hist"])]
    return [out[t] for t in sorted(out)]

def failed(s): return s["sent"] - s["codes"].get("200", 0)

def fail_pct(secs):
    n = sum(s["sent"] for s in secs)
    return round(100 * sum(map(failed, secs)) / n, 3) if n else None

def quantile(secs, bounds, q=0.99):
    """Upper bound of the histogram bucket that holds the q-quantile of successful requests, in ms."""
    h = [sum(x) for x in zip(*(s["hist"] for s in secs))] if secs else []
    n, c = sum(h), 0
    for i, v in enumerate(h):
        c += v
        if n and c >= q * n: return bounds[i] if i < len(bounds) else 9999
    return None

def recovery(secs, bounds, t0, window=30, end=300):
    """How long it stayed bad: seconds from the first bad moment after t0 to the start of the first 30 s window with
    every second <= 1 % failed and p99 <= 500 ms. 0 if it never got bad, None if it did not recover within `end`."""
    s = {x["t"]: x for x in secs}
    span = [t for t in range(int(t0), int(t0) + end) if t in s]
    bad = lambda t: failed(s[t]) > 0.01 * s[t]["sent"]
    ok = lambda t: all(u in s and not bad(u) for u in range(t, t + window)) and (quantile([s[u] for u in range(t, t + window)], bounds) or 9999) <= 500
    slow = lambda t: (quantile([s[u] for u in range(t, t + 5) if u in s], bounds) or 9999) > 500
    first = next((t for t in span if bad(t) or slow(t)), None)
    if first is None: return 0
    for t in range(first, int(t0) + end):
        if ok(t): return t - first
    return None

def shares(secs):
    """Where successful requests were answered: per zone, capacity tier and version, in percent."""
    out, n = {"zone": {}, "tier": {}, "version": {}}, 0
    for s in secs:
        for k, v in s["server"].items():
            n += v
            for dim, x in zip(out, k.split("|")): out[dim][x] = out[dim].get(x, 0) + v
    return {d: {k: round(100 * v / n, 1) for k, v in sorted(m.items())} for d, m in out.items()} if n else {}
