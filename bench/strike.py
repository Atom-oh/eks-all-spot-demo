"""Reclaim or terminate exactly the instances that were chosen for this run, and nothing else.
FIS finds its targets by tag. A fixed tag value can still sit on nodes of an earlier run that failed, and the next small test would
then take those nodes too. So every run gets its own tag value and its own copy of the experiment template, and before the start the
instances that carry the tag have to be the chosen ones. Whatever happens, the tag and the copy are removed again."""
import json, os, time, uuid
from run import E, aws, log, sh
TAG = "zonal-lab-fault"
COPIED = ("description", "stopConditions", "targets", "actions", "roleArn", "logConfiguration", "experimentOptions")

class Refused(Exception): pass

def instance_ids(nodes): return [n["spec"]["providerID"].split("/")[-1] for n in nodes]
def tagged():
    """instance id -> tag value, for the instances of this lab that are alive and carry the tag with any value."""
    r = aws("ec2", "describe-instances", "--filters", f"Name=tag:Project,Values={E['NAME']}", f"Name=tag-key,Values={TAG}", "Name=instance-state-name,Values=pending,running,stopping,stopped")["Reservations"]
    return {i["InstanceId"]: next(t["Value"] for t in i["Tags"] if t["Key"] == TAG) for x in r for i in x["Instances"]}
def verify(ids, value, wait=15):
    """A tag needs a moment until it can be read back. A tag on any other instance ends the run at once."""
    end = time.time() + wait
    while True:
        now = tagged(); other = {i: v for i, v in now.items() if i not in ids or v != value}
        if other:
            log("tagged but not chosen:", other)   # ids only go to the local log
            raise Refused(f"{len(other)} running instances carry {TAG} from another run. Nothing was started. Remove the tag from them and try again")
        if set(now) == set(ids): return
        if time.time() > end: raise Refused(f"only {len(now)} of {len(ids)} chosen instances are running and tagged. Nothing was started")
        time.sleep(1)
def copy_of(template, value):
    t = aws("fis", "get-experiment-template", "--id", template)["experimentTemplate"]; new = {q: t[q] for q in COPIED if t.get(q)}
    hit = [x for x in new["targets"].values() if TAG in x.get("resourceTags", {})]
    if len(hit) != 1: raise Refused("the experiment template does not choose its targets by the tag of this run")
    hit[0]["resourceTags"][TAG] = value
    return aws("fis", "create-experiment-template", "--cli-input-json", json.dumps(new | {"clientToken": str(uuid.uuid4()), "tags": {"Project": E["NAME"], "Name": f"{E['NAME']}-{value}"}}))["experimentTemplate"]["id"]
def quietly(*a):
    try: sh("aws", *a, "--region", E["AWS_REGION"])
    except Exception as e: log("CLEAN UP BY HAND:", a[0], a[1], repr(e)[:200])
def strike(template, ids, start):
    """start(template id) begins the experiment and returns (experiment id, start time) as soon as AWS acts on the targets."""
    if not ids: raise Refused("no node to hit")
    left = tagged()
    if left: log("tagged already:", left); raise Refused(f"{len(left)} running instances still carry {TAG} from another run. Nothing was started. Remove the tag from them and try again")
    value = f"run-{int(time.time())}-{uuid.uuid4().hex[:6]}"; mine = None
    try:
        sh("aws", "ec2", "create-tags", "--region", E["AWS_REGION"], "--resources", *ids, "--tags", f"Key={TAG},Value={value}")
        mine = copy_of(template, value); verify(ids, value)
        return start(mine)
    finally:   # the targets are fixed once the experiment runs, so the tag has done its work
        quietly("ec2", "delete-tags", "--resources", *ids, "--tags", f"Key={TAG},Value={value}")
        if mine: quietly("fis", "delete-experiment-template", "--id", mine)
