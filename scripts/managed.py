#!/usr/bin/env python3
"""What a Terraform state still holds, for 99-down.sh. Reads `terraform state pull` on stdin and prints shell variables.
It looks at the resources, not only at the outputs, because an apply that stopped half way may have no outputs."""
import json, shlex, sys
t = sys.stdin.read().strip(); s = json.loads(t) if t else {}   # no state at all: never applied here
if t and s.get("version") != 4: sys.exit("unknown state format")
out = {k: v.get("value") for k, v in s.get("outputs", {}).items()}
rows = [(r["mode"], r["type"], r["name"], i.get("attributes") or {}) for r in s.get("resources", []) for i in r["instances"]]
managed = [r for r in rows if r[0] == "managed"]
arns = [a["arn"].split(":") for _, _, _, a in managed if str(a.get("arn") or "").startswith("arn:") and a["arn"].count(":") >= 5]
first = lambda xs: next((x for x in xs if x), "")
at = lambda typ, key: first(a.get(key) for m, y, _, a in rows if y == typ)
vpcs = {a.get("vpc_id") for m, _, _, a in rows if m == "managed"} | {a.get("id") for _, y, _, a in rows if y == "aws_vpc"}   # every VPC that the state touches
vpc_arn = (str(at("aws_vpc", "arn")) + ":" * 5).split(":")   # terraform/ipv6 has no managed resource with an ARN
ca = at("aws_eks_cluster", "certificate_authority")
v = {"MANAGED": len(managed), "T_LINEAGE": s.get("lineage") or "", "T_VPCS": " ".join(sorted(filter(None, vpcs))), "T_VPC_REGION": vpc_arn[3], "T_VPC_ACCOUNT": vpc_arn[4], "T_ACCOUNT": first(p[4] for p in arns), "T_NAME": out.get("name") or first((a.get("tags_all") or a.get("tags") or {}).get("Project") for _, _, _, a in managed),
     "T_REGION": out.get("region") or first(p[3] for p in arns), "T_VPC": out.get("vpc_id") or at("aws_vpc", "id") or at("aws_nat_gateway", "vpc_id"), "T_NAT": at("aws_nat_gateway", "id"),
     "T_ENDPOINT": at("aws_eks_cluster", "endpoint"), "T_CA": ca[0]["data"] if ca else ""}
print("\n".join(f"{k}={shlex.quote(str(x))}" for k, x in v.items()))
