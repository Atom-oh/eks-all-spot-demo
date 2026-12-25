#!/usr/bin/env python3
"""Where do image layers go? Three nodes, one per zone, pull an image they have never seen, with and without the S3 gateway endpoint
in the route table of the nodes (CRITERIA.md, D). Needs lab_env.   nat.py images | run | read
Changes only the endpoint and the route table that terraform/cluster created, and puts the endpoint back whatever happens."""
import datetime, json, os, re, signal, subprocess, sys, tempfile, time
H = os.path.dirname(os.path.abspath(__file__)); sys.path.insert(0, f"{H}/../bench")
from run import AZ, E, aws, items, k, log, ready, sh
ORDER = [("without", 1), ("with", 1), ("with", 2), ("without", 2), ("without", 3), ("with", 3)]; MB = 300; OUT = f"{H}/results/nat.json"
tag = lambda c, n: f"nat-{c}-{n}-{os.environ.get('NAT_SET', '1')}"
def ours():
    f = ("--filters", f"Name=tag:Project,Values={E['NAME']}"); e = [x for x in aws("ec2", "describe-vpc-endpoints", *f)["VpcEndpoints"] if x["ServiceName"].endswith(".s3") and x["VpcEndpointType"] == "Gateway"]
    r = [x for x in aws("ec2", "describe-route-tables", *f)["RouteTables"] if any(a.get("SubnetId") == E["SUBNET_A"] for a in x["Associations"])]; n = [x for x in aws("ec2", "describe-nat-gateways", "--filter", f[1])["NatGateways"] if x["State"] == "available"]
    if not len(e) == len(r) == len(n) == 1: raise SystemExit(f"expected one endpoint, route table and NAT gateway of {E['NAME']}: {len(e)} {len(r)} {len(n)}")
    return e[0]["VpcEndpointId"], r[0]["RouteTableId"], n[0]["NatGatewayId"]
def endpoint(on):
    e, r, _ = ours(); have = r in aws("ec2", "describe-vpc-endpoints", "--vpc-endpoint-ids", e)["VpcEndpoints"][0]["RouteTableIds"]
    if have != on: aws("ec2", "modify-vpc-endpoint", "--vpc-endpoint-id", e, "--add-route-table-ids" if on else "--remove-route-table-ids", r)
    for _ in range(60):
        has = any(x.get("GatewayId") == e and x["State"] == "active" for x in aws("ec2", "describe-route-tables", "--route-table-ids", r)["RouteTables"][0]["Routes"])
        if has == on: time.sleep(15); return
        time.sleep(3)
    raise RuntimeError("the route did not change")
def images():
    for c, n in ORDER:
        with tempfile.TemporaryDirectory(dir=E["WORK"]) as d:
            subprocess.run(["cp", f"{H}/app/locality", d], check=True); open(f"{d}/blob", "wb").write(os.urandom(MB * 2**20)); open(f"{d}/Dockerfile", "w").write("FROM scratch\nCOPY --chmod=0755 locality /locality\nCOPY --chmod=0644 blob /blob\nUSER 65532:65532\nENTRYPOINT [\"/locality\"]\n")
            i = f"{E['IMAGE']}:{tag(c, n)}"; env = os.environ | {"DOCKER_CONFIG": f"{E['WORK']}/docker"}
            subprocess.run(["docker", "build", "-q", "--platform", "linux/arm64", "-t", i, d], check=True, env=env); subprocess.run(["docker", "push", "-q", i], check=True, env=env); subprocess.run(["docker", "rmi", i], check=True, env=env, stdout=subprocess.DEVNULL); log("pushed", tag(c, n))
def pull(c, n):
    inv = {v: q for q, v in AZ.items()}; i = f"{E['IMAGE']}:{tag(c, n)}"; name = f"pull-{c}-{n}"
    pods = [{"apiVersion": "v1", "kind": "Pod", "metadata": {"name": f"{name}-{z}", "namespace": "plain", "labels": {"app": "pull"}}, "spec": {"automountServiceAccountToken": False, "terminationGracePeriodSeconds": 1, "nodeSelector": {"zonal.lab/pool": "system", "topology.kubernetes.io/zone": inv[z]},
             "containers": [{"name": "c", "image": i, "args": ["serve"], "securityContext": {"allowPrivilegeEscalation": False, "runAsNonRoot": True, "runAsUser": 65532, "readOnlyRootFilesystem": True, "capabilities": {"drop": ["ALL"]}}}]}} for z in "abc"]
    k("apply", "-f", "-", inp=json.dumps({"apiVersion": "v1", "kind": "List", "items": pods}))
    try:
        for _ in range(150):
            p = [x for x in items("pods", "-n", "plain", "-l", "app=pull") if x["metadata"]["name"].startswith(name)]
            if len(p) == 3 and all(map(ready, p)): break
            time.sleep(2)
        else: raise RuntimeError("the images did not arrive")
        ev = [x["message"] for x in items("events", "-n", "plain") if x["reason"] == "Pulled" and x["involvedObject"]["name"].startswith(name + "-") and i in x["message"]]   # events outlive a run by an hour
        s = [re.search(r"in (?:(\d+)m)?([\d.]+)(ms|s)\b", m) for m in ev]; size = [int(m[1]) for m in (re.search(r"Image size: (\d+)", x) for x in ev) if m]
        return {"pull_s": sorted(round(60 * int(m[1] or 0) + float(m[2]) / (1000 if m[3] == "ms" else 1), 1) for m in s if m), "image_bytes": sum(size)}
    finally: k("delete", "pod", "-n", "plain", "-l", "app=pull", "--wait=true", t=60)
def run():
    rows = []; signal.signal(signal.SIGTERM, lambda *_: sys.exit("stopped"))   # so that "finally" also runs when somebody stops us
    try:
        for c, n in ORDER:
            endpoint(c == "with"); time.sleep(60 - time.time() % 60); a = time.time(); p = pull(c, n); time.sleep(65); b = (int(time.time()) // 60) * 60; time.sleep(max(0, b - time.time()))
            rows.append({"cond": c, "rep": n, "from": round(a), "to": b, **p}); log(rows[-1]); json.dump(rows, open(f"{E['WORK']}/locality/nat-raw.json", "w"))
    finally: endpoint(True); log("the endpoint is back")
def read():   # a regional NAT gateway reports per zone, so both dimensions are needed
    nat = ours()[2]; rows = json.load(open(f"{E['WORK']}/locality/nat-raw.json")); out = []; iso = lambda t: datetime.datetime.fromtimestamp(t, datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    for r in rows:
        q = {m: sum(sum(d["Sum"] for d in aws("cloudwatch", "get-metric-statistics", "--namespace", "AWS/NATGateway", "--metric-name", m, "--dimensions", f"Name=NatGatewayId,Value={nat}", f"Name=AvailabilityZone,Value={az}", "--start-time", iso(r["from"]), "--end-time", iso(r["to"]), "--period", "60", "--statistics", "Sum")["Datapoints"]) for az in AZ) for m in ("BytesInFromDestination", "BytesInFromSource")}
        out.append({"cond": r["cond"], "rep": r["rep"], "pull_s": r["pull_s"], "image_bytes": r["image_bytes"], "minutes": round((r["to"] - r["from"]) / 60), "nat_bytes": round(sum(q.values())), "nat_of_image_pct": round(100 * sum(q.values()) / r["image_bytes"], 1)}); print(out[-1])
    json.dump({"kind": "nat", "nodes": 3, "layer_mib": MB, "runs": out}, open(OUT, "w"), separators=(",", ":"))
if __name__ == "__main__": {"images": images, "run": run, "read": read}[sys.argv[1]]()
