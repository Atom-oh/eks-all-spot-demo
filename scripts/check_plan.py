#!/usr/bin/env python3
"""Refuse a Terraform plan that breaks the rules of a shared VPC.
usage: terraform show -json x.tfplan | check_plan.py [--allow-update]
Fails on: touching anything that already exists (without --allow-update: any action but create), a VPC, an internet gateway,
a public load balancer, public addresses on instances or subnets, and inbound rules open to the world."""
import json, sys
WORLD = {"0.0.0.0/0", "::/0"}
allowed = {("create",), ("no-op",), ("read",)} | ({("update",)} if "--allow-update" in sys.argv else set())
bad, count = [], {}
for r in json.load(sys.stdin).get("resource_changes", []):
    t, act, a = r["type"], tuple(r["change"]["actions"]), r["change"].get("after") or {}
    if r["mode"] != "managed": continue
    count[act] = count.get(act, 0) + 1
    say = lambda why: bad.append(f"{r['address']}: {why}")
    if act not in allowed: say(f"action {'/'.join(act)}")
    if act in {("no-op",), ("delete",)}: continue
    if t in {"aws_vpc", "aws_default_vpc", "aws_internet_gateway", "aws_default_security_group", "aws_default_network_acl", "aws_default_route_table", "aws_vpc_ipv4_cidr_block_association"}: say("forbidden type")
    if t in {"aws_lb", "aws_alb"} and not a.get("internal"): say("public load balancer")
    if t == "aws_elb" and not a.get("internal"): say("public load balancer")
    if a.get("associate_public_ip_address") or a.get("map_public_ip_on_launch"): say("public address")
    if t == "aws_eip" and a.get("instance"): say("elastic IP on an instance")
    if t == "aws_launch_template" and any(str(n.get("associate_public_ip_address")).lower() == "true" for n in a.get("network_interfaces") or []): say("public address")
    if t == "aws_vpc_security_group_ingress_rule" and {a.get("cidr_ipv4"), a.get("cidr_ipv6")} & WORLD: say("inbound from the world")
    if t == "aws_security_group_rule" and a.get("type") == "ingress" and set((a.get("cidr_blocks") or []) + (a.get("ipv6_cidr_blocks") or [])) & WORLD: say("inbound from the world")
    if t == "aws_security_group" and any(set((i.get("cidr_blocks") or []) + (i.get("ipv6_cidr_blocks") or [])) & WORLD for i in a.get("ingress") or []): say("inbound from the world")
    if t == "aws_eks_cluster" and any(v.get("endpoint_public_access") for v in a.get("vpc_config") or []): say("public API endpoint")
print({"/".join(k): v for k, v in count.items()})
print("\n".join(["REFUSED"] + bad) if bad else "plan ok")
sys.exit(bool(bad))
