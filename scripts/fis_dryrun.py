#!/usr/bin/env python3
"""Resolve the targets of the fault templates that do not depend on a run (actionsMode=skip-all) and fail if one is not ours: the zone cut,
no capacity (the target is the IAM role of Karpenter) and the reclaim of the older setup. The templates that hit application or search
nodes have no target before a run chooses one; bench/strike.py checks those right before it starts them.
Run through: bash -c 'source scripts/lib.sh; lab_env; python3 scripts/fis_dryrun.py'"""
import json, os, subprocess, sys, time
E = os.environ
def aws(*a): return json.loads(subprocess.run(["aws", *a, "--region", E["AWS_REGION"], "--output", "json"], capture_output=True, text=True, check=True).stdout)
mine = {E["SUBNET_" + z] for z in "ABC"} | {i["InstanceId"] for r in aws("ec2", "describe-instances", "--filters", f"Name=tag:Project,Values={E['NAME']}")["Reservations"] for i in r["Instances"]}
def flat(d, at=""): return {q: t for k, v in d.items() for q, t in (flat(v, f"{at}{k}/") if isinstance(v, dict) else {at + k: v}).items()}
runs = flat(json.loads(E["FIS"])) | {"no_capacity/all": json.loads(E["NODE_FIS"])["no_capacity_anywhere"]}
def start(t):   # one after the other: the quota is five active experiments
    return aws("fis", "start-experiment", "--experiment-template-id", t, "--experiment-options", "actionsMode=skip-all", "--tags", f"Project={E['NAME']}")["experiment"]["id"]
bad = 0
for name, t in runs.items():
    i = start(t)
    for _ in range(40):
        s = aws("fis", "get-experiment", "--id", i)["experiment"]["state"]
        if s["status"] in ("completed", "failed", "stopped", "cancelled"): break
        time.sleep(1)
    t = [x["targetInformation"] for x in aws("fis", "list-experiment-resolved-targets", "--experiment-id", i)["resolvedTargets"]]
    ids = [v.rsplit("/", 1)[-1] for x in t for k, v in x.items() if k.endswith("Arn") or k.endswith("arn")]
    foreign = [q for q in ids if q not in mine and not ("no_capacity" in name and q == E["NAME"] + "-karpenter")]
    bad += bool(foreign) or s["status"] != "completed"; print(f"{name:16} {s['status']:10} targets={len(ids)} foreign={len(foreign)} {s.get('reason', '') if s['status'] != 'completed' else ''}")
sys.exit(bool(bad))
