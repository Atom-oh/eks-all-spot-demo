"""Reclaim or terminate exactly the instances that were chosen for this run, and nothing else.
FIS finds its targets by tag. A fixed tag value can still sit on nodes of an earlier run that failed, and the next small test would
then take those nodes too. So every run gets its own tag value and its own copy of the experiment template, and before the start the
instances that carry the tag have to be the chosen ones. Whatever happens, the tag and the copy are removed again."""
import atexit, json, time, uuid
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
    except Exception as e:
        text = f"NOT DONE, do it by hand: aws {' '.join(a)}"; log(text, repr(e)[:200]); atexit.register(print, text, flush=True)   # once more as the last line
def resolved(experiment, wait=15):
    """The instances that FIS really took. The list can be a moment late."""
    end = time.time() + wait
    while True:
        r = aws("fis", "list-experiment-resolved-targets", "--experiment-id", experiment)["resolvedTargets"]
        got = {v.split("/")[-1] for x in r for v in x.get("targetInformation", {}).values() if ":instance/" in v}
        if got or time.time() > end: return got
        time.sleep(1)
def strike(template, ids, start):
    """start(template id) begins the experiment and returns (experiment id, start time) as soon as AWS acts on the targets."""
    if not ids: raise Refused("no node to hit")
    left = tagged()
    if left: log("tagged already:", left); raise Refused(f"{len(left)} running instances still carry {TAG} from another run. Nothing was started. Remove the tag from them and try again")
    value = f"run-{int(time.time())}-{uuid.uuid4().hex[:6]}"; mine = None
    try:
        sh("aws", "ec2", "create-tags", "--region", E["AWS_REGION"], "--resources", *ids, "--tags", f"Key={TAG},Value={value}")
        mine = copy_of(template, value); verify(ids, value)
        exp, at = start(mine)
        try: got = resolved(exp)
        except Exception as e: got = repr(e)[:100]
        except BaseException: quietly("fis", "stop-experiment", "--id", exp); raise   # Ctrl-C: nobody looks at the targets any more
        if got != set(ids):   # a notice that is out cannot be taken back, but the run does not count
            quietly("fis", "stop-experiment", "--id", exp); log("chosen:", ids, "FIS took:", got)
            raise Refused(f"FIS took {len(got) if isinstance(got, set) else 'unknown'} instances, and they are not the {len(ids)} chosen ones")
        return exp, at
    finally:   # the targets are fixed once the experiment runs, so the tag has done its work
        quietly("ec2", "delete-tags", "--resources", *ids, "--tags", f"Key={TAG},Value={value}")
        if mine: quietly("fis", "delete-experiment-template", "--id", mine)
