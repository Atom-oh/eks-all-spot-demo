#!/usr/bin/env python3
"""Resolve the targets of every fault template without running it (actionsMode=skip-all) and fail if one is not ours.
Run through: bash -c 'source scripts/lib.sh; lab_env; python3 scripts/fis_dryrun.py'"""
import json, os, subprocess, sys, time
E = os.environ
def aws(*a): return json.loads(subprocess.run(["aws", *a, "--region", E["AWS_REGION"], "--output", "json"], capture_output=True, text=True, check=True).stdout)
mine = {E["SUBNET_" + z] for z in "ABC"} | {i["InstanceId"] for r in aws("ec2", "describe-instances", "--filters", f"Name=tag:Project,Values={E['NAME']}")["Reservations"] for i in r["Instances"]}
runs = {f"{k}/{z}": t for k, v in json.loads(E["FIS"]).items() for z, t in v.items()}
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
    foreign = [q for q in ids if q not in mine and not (name.startswith("no_capacity") and q == E["NAME"] + "-karpenter")]
    bad += bool(foreign) or s["status"] != "completed"; print(f"{name:16} {s['status']:10} targets={len(ids)} foreign={len(foreign)} {s.get('reason', '') if s['status'] != 'completed' else ''}")
sys.exit(bool(bad))
