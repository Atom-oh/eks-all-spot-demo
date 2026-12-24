#!/usr/bin/env python3
"""EC2 limits API calls per account and Region, so a run here can slow down somebody else's cluster. After every run this reads
CloudTrail and stops the campaign when a call that is not ours was throttled. CloudTrail is late, so it first waits until the events can be there.
usage: account.py FROM TO (ISO times, UTC): only look."""
import datetime, json, os, subprocess, sys, time
LATE = 15 * 60
UTC = datetime.timezone.utc
def seen(): return os.path.join(os.environ["WORK"], "account-checked.txt")
def throttled(events, mine):
    """Throttled calls: (how many of ours, the others as time, role and call)."""
    ours, others = 0, []
    for d in events:
        if not any(w in (d.get("errorCode") or "") for w in ("RequestLimitExceeded", "Throttl")): continue
        u = d.get("userIdentity") or {}; role = ((u.get("sessionContext") or {}).get("sessionIssuer") or {}).get("userName") or u.get("invokedBy") or u.get("type") or "unknown"
        if role == mine or role.startswith(mine + "-"): ours += 1
        else: others.append((d.get("eventTime"), role, d.get("eventName")))
    return ours, sorted(others, key=str)
def read(a, b):
    iso = lambda t: datetime.datetime.fromtimestamp(t, UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    r = subprocess.run(["aws", "cloudtrail", "lookup-events", "--region", os.environ["AWS_REGION"], "--lookup-attributes", "AttributeKey=EventSource,AttributeValue=ec2.amazonaws.com",
                        "--start-time", iso(a), "--end-time", iso(b), "--query", "Events[].CloudTrailEvent", "--output", "json"], capture_output=True, text=True, env=os.environ | {"AWS_RETRY_MODE": "standard", "AWS_MAX_ATTEMPTS": "15"})
    if r.returncode: raise RuntimeError(r.stderr.strip()[-200:])
    return [json.loads(x) for x in json.loads(r.stdout) or []]
def gate(since=None):
    """Looks at everything since the last look. Not being able to look also stops."""
    end = time.time(); a = float(open(seen()).read()) if os.path.exists(seen()) else since
    if a is None: sys.exit("account check: no start time")
    print("account check waits for CloudTrail", flush=True); time.sleep(LATE)
    try: ev = read(a, end)
    except (RuntimeError, ValueError) as e: sys.exit(f"ACCOUNT CHECK FAILED: {e}")
    if not ev: sys.exit("ACCOUNT CHECK FAILED: no events at all")
    ours, others = throttled(ev, os.environ["NAME"]); print("account check:", len(ev), "EC2 calls, throttled: ours", ours, "others", len(others), flush=True)
    if others: sys.exit(f"ABORT: calls of others were throttled: {others[:5]}")
    open(seen(), "w").write(str(end))
if __name__ == "__main__":
    t = [datetime.datetime.fromisoformat(x.replace("Z", "+00:00")).timestamp() for x in sys.argv[1:3]]; ev = read(*t); print(len(ev), "EC2 calls", throttled(ev, os.environ["NAME"]))
