#!/usr/bin/env python3
"""Running cost estimate from resource hours (not the bill). `06-cost.py sample` appends one line to $WORK/cost.csv, run it every 5 minutes;
`06-cost.py total` adds it up. Estimate only: data transfer and logs are added by hand. FIS minutes and DynamoDB requests come from their own APIs."""
import concurrent.futures, csv, datetime, json, math, os, subprocess, sys, time
E = os.environ; F = f"{E['WORK']}/cost.csv"; R, N = E["AWS_REGION"], E["NAME"]
aws = lambda *a, r=R: json.loads(subprocess.run(["aws", *a, "--region", r, "--output", "json"], capture_output=True, text=True, check=True, env={**os.environ, "AWS_RETRY_MODE": "adaptive", "AWS_MAX_ATTEMPTS": "8"}).stdout or "{}")
FIX = {"eks": .10, "nat_per_az": .059, "eip": .005, "gp3_gb_h": .0912 / 730}   # Seoul list prices, USD per hour
def od(t, cache={}):
    p = f"{E['WORK']}/od.json"; c = json.load(open(p)) if os.path.exists(p) else {}
    if t not in c:
        x = json.loads(aws("pricing", "get-products", "--service-code", "AmazonEC2", "--filters", *[f"Type=TERM_MATCH,Field={f},Value={v}" for f, v in (("instanceType", t), ("regionCode", R), ("operatingSystem", "Linux"), ("tenancy", "Shared"), ("preInstalledSw", "NA"), ("capacitystatus", "Used"))], r="us-east-1")["PriceList"][0])
        c[t] = float(next(iter(next(iter(x["terms"]["OnDemand"].values()))["priceDimensions"].values()))["pricePerUnit"]["USD"]); json.dump(c, open(p, "w"))
    return c[t]
def sample():
    tag = f"Name=tag:Project,Values={N}"
    i = [x for r in aws("ec2", "describe-instances", "--filters", tag, "Name=instance-state-name,Values=pending,running,shutting-down")["Reservations"] for x in r["Instances"]]
    spot = {}
    for t in {x["InstanceType"] for x in i if x.get("InstanceLifecycle") == "spot"}:
        for h in aws("ec2", "describe-spot-price-history", "--instance-types", t, "--product-descriptions", "Linux/UNIX", "--start-time", time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()))["SpotPriceHistory"]: spot[t, h["AvailabilityZone"]] = float(h["SpotPrice"])
    s = sum(spot[x["InstanceType"], x["Placement"]["AvailabilityZone"]] for x in i if x.get("InstanceLifecycle") == "spot"); o = sum(od(x["InstanceType"]) for x in i if x.get("InstanceLifecycle") != "spot")
    v = sum(x["Size"] for x in aws("ec2", "describe-volumes", "--filters", tag)["Volumes"]) * FIX["gp3_gb_h"]
    n = sum(3 * FIX["nat_per_az"] for g in aws("ec2", "describe-nat-gateways", "--filter", tag)["NatGateways"] if g["State"] in ("pending", "available")) + FIX["eip"] * len(aws("ec2", "describe-addresses", "--filters", tag)["Addresses"])
    c = FIX["eks"] * (N in aws("eks", "list-clusters")["clusters"])
    new = not os.path.exists(F)
    with open(F, "a") as f:
        w = csv.writer(f)
        if new: w.writerow(["unix", "on_demand", "spot", "volumes", "network", "eks", "instances"])
        w.writerow([int(time.time()), *(round(q, 5) for q in (o, s, v, n, c)), len(i)])
def fis():
    """Started action minutes of our experiments (FIS keeps them 120 days); every action counts, a part of a minute as a whole one."""
    mine = [e["id"] for e in aws("fis", "list-experiments")["experiments"] if e.get("tags", {}).get("Project") == N]
    with concurrent.futures.ThreadPoolExecutor(8) as p: got = list(p.map(lambda i: aws("fis", "get-experiment", "--id", i)["experiment"], mine))
    n = sum(max(1, math.ceil((when(a.get("endTime")) - when(a["startTime"])) / 60)) for e in got for a in e["actions"].values() if a.get("startTime"))
    return .10 * n
def when(t): return datetime.datetime.fromisoformat(t).timestamp() if isinstance(t, str) else t or time.time()
def dynamodb():
    day = lambda d: time.strftime("%Y-%m-%dT00:00:00Z", time.gmtime(time.time() + d * 86400)); usd = 0
    for m, p in (("ConsumedWriteCapacityUnits", .68e-6), ("ConsumedReadCapacityUnits", .1355e-6)):
        usd += p * sum(x["Sum"] for x in aws("cloudwatch", "get-metric-statistics", "--namespace", "AWS/DynamoDB", "--metric-name", m, "--dimensions", f"Name=TableName,Value={N}-ledger", "--start-time", day(-13), "--end-time", day(1), "--period", "3600", "--statistics", "Sum")["Datapoints"])
    return usd
def total():
    rows = [[float(x) for x in r] for r in list(csv.reader(open(F)))[1:]]; usd = [0] * 5
    for a, b in zip(rows, rows[1:]): usd = [u + (b[0] - a[0]) / 3600 * (x + y) / 2 for u, x, y in zip(usd, a[1:6], b[1:6])]
    more = {"fis": round(fis(), 2), "dynamodb": round(dynamodb(), 2), "extra": float(sys.argv[2]) if len(sys.argv) > 2 else 0}; extra = sum(more.values())
    print(json.dumps({"hours": round((rows[-1][0] - rows[0][0]) / 3600, 2), **dict(zip(("on_demand", "spot", "volumes", "network", "eks"), (round(u, 2) for u in usd))), **more, "total_usd": round(sum(usd) + extra, 2), "now_usd_per_hour": round(sum(rows[-1][1:6]), 3)}))
{"sample": sample, "total": total}[sys.argv[1]]()
