#!/usr/bin/env python3
"""The run lists of CRITERIA.md section 10. usage: farebatch.py LIST [--list] [--dry]
Finished runs are skipped, a void one is repeated once. A violated ledger (exit 3) stops everything at once, and so does the cost limit.
"farebatch.py choose delay|arm" applies the rule written down in CRITERIA.md to the finished runs and keeps the answer in
bench/chosen.json, which the later lists read."""
import json, os, subprocess, sys, time
H = os.path.dirname(os.path.abspath(__file__)); OUT = f"{H}/../measurements/fare"
C = json.load(open(f"{H}/chosen.json")) if os.path.exists(f"{H}/chosen.json") else {}
D = ["--delay", str(C.get("delay", 60))]; ARM = str(C.get("arm", 3)); LEAD = ["--lead", str(C.get("lead", 420))]
sale = lambda arm, rep, *x: ["sale", "--arm", str(arm), "--rep", str(rep), *D, *(LEAD if str(arm) == "4" else []), *x]
rec = lambda label, rep, *x: ["reclaim", "--label", label, "--rep", str(rep), *x]
LISTS = {
    "delay": [rec("C", 1, "--long", "--fault", f, "--delay", d, "--tag", "q") for f in ("guard-off", "three") for d in ("60", "30")],
    "arms": [sale(a, i) for i in (1, 2, 3) for a in ((1, 2, 3, 4), (4, 3, 2, 1), (2, 1, 4, 3))[i - 1]],   # the order changes, so that the hour of the day favours nobody
    "faults": [sale(ARM, i, "--fault", f) for i in (1, 2, 3) for f in ("all-before", "three", "all", "spotshort")] + [rec("C", i, *D, "--fault", "crash") for i in (1, 2, 3)],
    "kc": [rec(l, i, *D, "--long", *r) for i in (1, 2, 3) for r in ([], ["--room"]) for l in (("K", "C") if i % 2 else ("C", "K"))],
    "place": [rec("C", i, *D, "--long", "--anywhere") for i in (1, 2, 3)],
    "stories": [sale(ARM, i, "--story", s) for i in (1, 2, 3) for s in "de"] + [sale(ARM, 1, "--story", s) for s in "bcfg"],
    # the order of the first article, see the change log of CRITERIA.md
    "crash": [rec("C", i, *D, "--fault", "crash") for i in (1, 2, 3)],
    "sale-faults": [sale(ARM, i, "--fault", f) for i in (1, 2, 3) for f in ("three", "all", "spotshort")],
    "missed": [sale(ARM, i, "--story", "e") for i in (1, 2, 3)],
    # "strong" brings 26 query Pods per zone instead of 15, chosen after the results of arm 2 were known
    "strong": [sale(5, i) for i in (1, 2, 3)] + [sale(5, 1, "--story", "d")],
    "single": [sale(ARM, 1, "--fault", f, *(["--zone", "a"] if f == "zone" else [])) for f in ("terminate", "three+nocap", "three+guard", "zone")],
}
def name(a):   # the same rule as in fare.py
    g = lambda f, d="": a[a.index(f) + 1] if f in a else d
    dash = lambda v: f"-{v}" if v else ""
    if a[0] == "sale": return f"sale-arm{g('--arm')}-{g('--story', 'a')}{dash(g('--fault'))}{dash(g('--tag'))}-{g('--rep')}.json"
    return f"{g('--label')}-{g('--fault') or 'three'}{'-room' * ('--room' in a)}{'-long' * ('--long' in a)}{'-anywhere' * ('--anywhere' in a)}{'-delay' + g('--delay') if g('--delay', '60') != '60' and g('--label') != 'K' else ''}{dash(g('--tag'))}-{g('--rep')}.json"
def void(n): return not os.path.exists(f"{OUT}/{n}") or "void" in (d := json.load(open(f"{OUT}/{n}"))) or not d["load_ok"]
def unchecked():
    """A finished run that the account check (account.py) has not looked at yet."""
    from account import seen
    t = float(open(seen()).read()) if os.path.exists(seen()) else 0
    return any(os.path.getmtime(f"{OUT}/{f}") > t for f in os.listdir(OUT))
def spent():
    for wait in (5, 15, 30, 60, 0):   # a throttled API call must not end the campaign, not knowing the cost must
        r = subprocess.run([f"{H}/../scripts/06-cost.sh", "total"], capture_output=True, text=True)
        if r.returncode == 0: return json.loads(r.stdout)["total_usd"]
        print("cost query failed:", r.stderr.strip()[-200:], flush=True); time.sleep(wait)
    sys.exit("the cost is unknown")
def choose(what):
    import farereport as R
    v = R.delay(R.load())[1] if what == "delay" else R.arms(R.load())[2]["arm"]
    if v is None: sys.exit(f"cannot choose {what}: runs are missing")
    json.dump(C | {what: v}, open(f"{H}/chosen.json", "w")); print("CHOSEN", what, v)
if __name__ == "__main__":
    if sys.argv[1] == "choose": choose(sys.argv[2]); sys.exit()
    todo = LISTS[sys.argv[1]]
    if "--list" in sys.argv: print("\n".join(f"{'' if void(name(a)) else 'done '}{name(a)}" for a in todo)); sys.exit()
    from account import gate
    if any(a[a.index("--fault") + 1] in ("all", "all-before") for a in todo if "--fault" in a and void(name(a))) and os.environ.get("MASS_RECLAIM") != "approved":
        sys.exit("this list replaces dozens of nodes at once, which can use up the EC2 call limit of the whole account: set MASS_RECLAIM=approved only when the owner of the account agrees")
    if unchecked(): gate(time.time() - 3600)
    for a in todo:
        n = name(a)
        for attempt in (1, 2):
            if not void(n): break
            usd = spent()
            print("COST", usd, "NEXT", n, flush=True)
            if usd > float(os.environ.get("STOP_USD", 150)): sys.exit(f"COST LIMIT at {usd}")
            if "zone" in a: subprocess.run([f"{H}/../scripts/02-tunnel.sh", "start", "a"], check=True)
            began = time.time(); r = subprocess.run([sys.executable, f"{H}/fare.py", *a]).returncode
            if r == 3: sys.exit(f"LEDGER VIOLATED in {n}, everything stops")
            if r or void(n): print("VOID", n, "attempt", attempt, flush=True); time.sleep(20)
            gate(began)
        else:
            if void(n): sys.exit(f"giving up at {n}")
    print("BATCH DONE", sys.argv[1])
