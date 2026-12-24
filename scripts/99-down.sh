#!/usr/bin/env bash
# Remove everything this sample created and prove it. The Terraform state says what there is to remove. When it is empty,
# nothing is deleted and this only looks (again) for leftovers. Exit code 0 only if the state and the AWS APIs are both empty.
source "$(dirname "$0")/lib.sh"
FAILED=(); fail() { log "FAILED: $1"; FAILED+=("$1"); }
finish() { [[ ${#FAILED[@]} == 0 ]] && return 0; log "not finished:"; printf '  - %s\n' "${FAILED[@]}"; exit 1; }
KC="$WORK/kubeconfig"; kc() { kubectl --kubeconfig "$KC" "$@"; }   # never the kubeconfig of the user
state() { terraform -chdir="$1" state pull; }
stop_pid() {   # stop_pid FILE WORDS [group]: only a process whose command line still is the one that we started
  local p; [[ -f "$1" ]] || return 0; p="$(cat "$1")"
  if [[ "$p" =~ ^[0-9]+$ && "$(ps -o args= -p "$p" 2>/dev/null)" == *$2* ]]; then
    kill "$p" || { log "WARNING: process $p ($2) is still running, stop it by hand"; return 0; }
    [[ -z "${3:-}" ]] || kill -- -"$p" 2>/dev/null || true
  fi
  rm -f "$1"
}
# ---- what is there? A state that cannot be read is not an empty one. ----
IPV6="$ROOT/terraform/ipv6"
s6="$(state "$IPV6")" && f6="$(python3 "$ROOT/scripts/managed.py" <<<"$s6")" || { fail "the state in terraform/ipv6 cannot be read, nothing was deleted"; finish; }
s="$(state "$TF")" && f="$(python3 "$ROOT/scripts/managed.py" <<<"$s")" || { fail "the state in terraform/cluster cannot be read, nothing was deleted"; finish; }
eval "$f6"; M6=$MANAGED VPCS6="$T_VPCS" ACCOUNT6="${T_ACCOUNT:-$T_VPC_ACCOUNT}" REGION6="${T_REGION:-$T_VPC_REGION}"; eval "$f"; M=$MANAGED; unset s s6 f f6

# ---- whose is it? WORK can be shared, so what is kept there carries the folder and the lineage of the state in its name. ----
[[ -n "$T_LINEAGE" ]] || { fail "cannot be confirmed: terraform/cluster has no state, so nothing says what was deployed from this folder"; finish; }
ID="$(deploy_id "$T_LINEAGE")"
if [[ $M == 0 ]]; then
  records=("$WORK/down-$ID"-*.env)
  [[ ${#records[@]} == 1 && -f "${records[0]}" ]] || { fail "cannot be confirmed: the state is empty and $WORK/down-$ID-*.env is not exactly one record of what was deployed from this folder (another folder, another WORK, or two names)"; finish; }
  source "${records[0]}"
else
  ACCOUNT="$T_ACCOUNT" NAME="$T_NAME" AWS_REGION="$T_REGION" VPC="$T_VPC" NAT="$T_NAT"
  [[ -n "$ACCOUNT" && -n "$NAME" && -n "$AWS_REGION" ]] || { fail "the state has resources but not their account, name and Region, nothing was deleted"; finish; }
fi
export AWS_REGION
me="$(aws sts get-caller-identity --query Account --output text)" || { fail "the current AWS account cannot be read, nothing was deleted"; finish; }
[[ "$me" == "$ACCOUNT" ]] || { fail "the current AWS account is not the one of this deployment, nothing was deleted"; finish; }
if [[ $M != 0 ]]; then
  record="$WORK/down-$ID-$ACCOUNT-$AWS_REGION-$NAME.env"
  # an apply or destroy that stopped half way can lack some of it; an earlier run of the same deployment may know
  if [[ -f "$record" ]]; then old="$(source "$record"; echo "$VPC $NAT")"; [[ -n "$VPC" ]] || VPC="${old% *}"; [[ -n "$NAT" ]] || NAT="${old#* }"; fi
  declare -p ACCOUNT NAME AWS_REGION VPC NAT >"$record"
fi
stop_pid "$WORK/cost-$ID.pid" "06-cost.sh loop"   # that it cannot be stopped is no reason to keep paying for the rest
ec2() { aws ec2 "$@" --region "$AWS_REGION" --output text; }
mine=(--filters "Name=tag:Project,Values=$NAME")

own_cluster() {   # name and tags can be those of another deployment; the endpoint cannot
  local now; [[ -n "$T_ENDPOINT" ]] || return 1
  now="$(aws eks describe-cluster --name "$NAME" --region "$AWS_REGION" --query cluster.endpoint --output text)" && [[ "$now" == "$T_ENDPOINT" ]]
}
same_cluster() {   # through the tunnel the address is 127.0.0.1, so the name and the CA that TLS checks have to be the ones of our cluster
  [[ -n "$T_ENDPOINT" && -n "$T_CA" && -f "$KC" ]] || return 1
  kc config view --raw --minify -o json | python3 -c '
import json, sys
c = json.load(sys.stdin)["clusters"][0]["cluster"]; host = lambda u: u.split("//")[-1].split("/")[0].split(":")[0]
sys.exit(not ((c.get("tls-server-name") or host(c["server"])) == host(sys.argv[1]) and c.get("certificate-authority-data") == sys.argv[2] and not c.get("insecure-skip-tls-verify")))' "$T_ENDPOINT" "$T_CA"
}
terminate_leftovers() {   # nodes of Karpenter: our Project tag, our cluster and our VPC, all three
  local left; [[ -n "$VPC" ]] || { fail "the VPC is unknown, so instances of Karpenter were not terminated"; return 0; }
  left="$(ec2 describe-instances "${mine[@]}" "Name=vpc-id,Values=$VPC" "Name=tag:kubernetes.io/cluster/$NAME,Values=owned" "Name=tag-key,Values=karpenter.sh/nodepool" "Name=instance-state-name,Values=pending,running,stopping,stopped,shutting-down" --query 'Reservations[].Instances[].InstanceId')" || { fail "instances of Karpenter could not be listed"; return 0; }
  [[ -n "$left" && "$left" != None ]] || return 0
  log "terminating Karpenter leftovers: $left"
  ec2 terminate-instances --instance-ids $left >/dev/null && aws ec2 wait instance-terminated --region "$AWS_REGION" --instance-ids $left || fail "instances of Karpenter could not be terminated"
}
remove_cluster() {
  if ! own_cluster; then log "SKIPPED: the cluster in the state is not confirmed to be the one that runs as $NAME, so only what is in the state is removed"
    stop_pid "$WORK/tunnel-$ID.pid" "02-tunnel.sh supervise" group; destroy "$TF" cluster; return 0
  fi
  if ! same_cluster; then log "SKIPPED: $KC does not point to the cluster of this deployment, so nothing is deleted through Kubernetes"
  elif ! kc --request-timeout=15s get --raw /readyz >/dev/null 2>&1; then log "SKIPPED: the Kubernetes API does not answer (scripts/02-tunnel.sh start)"
  else   # Karpenter must take its nodes away while it is still alive. What stays behind here is found below and by the check
    kc delete fareapp --all -n fare --ignore-not-found --timeout=120s || true
    kc delete zonalservice --all -n fare --ignore-not-found --timeout=120s || true
    kc delete ns fare --ignore-not-found --wait=false || true
    kc delete webapp --all -n web --ignore-not-found --timeout=120s || true
    kc delete ns web signals --ignore-not-found --wait=false || true
    kc delete ns search --ignore-not-found --timeout=300s || true   # volumes first, while their driver is still there
    kc delete storageclass gp3 --ignore-not-found || true
    kc delete nodepool --all --ignore-not-found --timeout=300s || true
    kc delete ec2nodeclass --all --ignore-not-found --timeout=120s || true
  fi
  terminate_leftovers
  # copies of a run that was killed
  local t; for t in $(aws fis list-experiment-templates --region "$AWS_REGION" --query "experimentTemplates[?tags.Project=='$NAME' && starts_with(tags.Name || '', '$NAME-run-')].id" --output text); do
    [[ "$t" != EXT* ]] || aws fis delete-experiment-template --region "$AWS_REGION" --id "$t" >/dev/null || fail "FIS template $t could not be deleted"
  done
  stop_pid "$WORK/tunnel-$ID.pid" "02-tunnel.sh supervise" group
  destroy "$TF" cluster
}
destroy() {   # the state decides whether it worked, not the text on the screen
  local l="$WORK/tf-destroy-$2.log" f
  terraform -chdir="$1" destroy -no-color -input=false -auto-approve >"$l" 2>&1 || fail "terraform destroy in terraform/$2, see $l"
  grep -E 'Destroy complete|Error:' "$l" || true
  f="$(state "$1" | python3 "$ROOT/scripts/managed.py")" || { fail "the state in terraform/$2 cannot be read after the destroy"; return 0; }
  f="$(eval "$f"; echo "$MANAGED")"; [[ "$f" == 0 ]] || fail "terraform/$2 still has $f resources in its state"
}
if [[ $M == 0 && $M6 == 0 ]]; then log "the Terraform state is empty: only checking, nothing is deleted"
else
  [[ $M == 0 ]] || remove_cluster
  if [[ $M6 != 0 ]]; then
    # its own state says where it is, and that has to be where the cluster was; one VPC, not none or several
    if [[ -z "$VPC" || "$ACCOUNT6 $REGION6 $VPCS6" != "$ACCOUNT $AWS_REGION $VPC" ]]; then fail "the IPv6 range was kept: its account, Region and VPC are unknown or not those of the cluster"
    elif ! others="$(ec2 describe-subnets --filters "Name=vpc-id,Values=$VPCS6" --query 'Subnets[?Ipv6CidrBlockAssociationSet[?Ipv6CidrBlockState.State==`associated`]].SubnetId')"; then fail "the IPv6 range was kept: its subnets could not be listed"
    elif [[ -n "$others" && "$others" != None ]]; then fail "the IPv6 range was kept: other subnets use it: $others"
    else destroy "$IPV6" ipv6; fi
  fi
fi

log "checking what is left (a resource that is still DELETING counts as left)"
# An error is only good news when it says that the thing does not exist; anything else counts as not checked.
left() {
  local v e; e="$(mktemp -p "$WORK")"
  if ! v="$("${@:2}" 2>"$e")"; then
    if grep -qE 'NotFound|NonExistent|does not exist|NoSuch' "$e"; then v=""; else v="NOT CHECKED: $(tr '\n' ' ' <"$e" | cut -c1-160)"; fi
  fi
  rm -f "$e"; [[ "$v" == None ]] && v=""
  if [[ -z "$v" ]]; then echo "  ok    $1"; else echo "  LEFT  $1: $v"; touch "$WORK/left"; fi
}
# The tagging API goes on listing what was deleted, and records that cannot be deleted (fleet requests of Karpenter, FIS experiments).
# The kinds that check() asks for by themselves are therefore left out here; every other kind counts as left.
tagged() {
  local v; v="$(aws resourcegroupstaggingapi get-resources --region "$AWS_REGION" --tag-filters "Key=Project,Values=$NAME" --query 'ResourceTagMappingList[].ResourceARN' --output text)" || return 1
  tr '\t ' '\n\n' <<<"$v" | grep -vE '^(None)?$|^arn:[^:]*:ec2:[^:]*:[^:]*:(instance|volume|subnet|network-interface|elastic-ip|natgateway|route-table|security-group|security-group-rule|vpc-endpoint|launch-template|vpc-flow-log|spot-instances-request|fleet)/|^arn:[^:]*:fis:[^:]*:[^:]*:experiment/' | head -20 || true
}
check() {
rm -f "$WORK/left"
left instances ec2 describe-instances "${mine[@]}" "Name=instance-state-name,Values=pending,running,stopping,stopped,shutting-down" --query 'Reservations[].Instances[].InstanceId'
left volumes ec2 describe-volumes "${mine[@]}" --query 'Volumes[].VolumeId'
left subnets ec2 describe-subnets "${mine[@]}" --query 'Subnets[].SubnetId'
left "network interfaces" ec2 describe-network-interfaces "${mine[@]}" --query 'NetworkInterfaces[].NetworkInterfaceId'
left "elastic IPs" ec2 describe-addresses "${mine[@]}" --query 'Addresses[].AllocationId'
left "NAT gateway" ec2 describe-nat-gateways --filter "Name=tag:Project,Values=$NAME" "Name=state,Values=pending,available,deleting,failed" --query 'NatGateways[].State'
left "route tables" ec2 describe-route-tables "${mine[@]}" --query 'RouteTables[].RouteTableId'
if [[ -n "$NAT" ]]; then
left "routes to the NAT gateway" ec2 describe-route-tables --filters "Name=route.nat-gateway-id,Values=$NAT" --query 'RouteTables[].RouteTableId'
left "route tables of the NAT gateway" ec2 describe-route-tables --filters "Name=association.gateway-id,Values=$NAT" --query 'RouteTables[].RouteTableId'
fi
left "security groups" ec2 describe-security-groups "${mine[@]}" --query 'SecurityGroups[].GroupId'
left "security group rules" ec2 describe-security-group-rules "${mine[@]}" --query 'SecurityGroupRules[].SecurityGroupRuleId'
left "Spot requests" ec2 describe-spot-instance-requests "${mine[@]}" "Name=state,Values=open,active" --query 'SpotInstanceRequests[].SpotInstanceRequestId'
left fleets ec2 describe-fleets --query "Fleets[?Tags[?Key=='Project' && Value=='$NAME'] && !contains(['deleted', 'failed'], FleetState)].FleetId"   # not the instant ones: those only start instances once
left endpoints ec2 describe-vpc-endpoints "${mine[@]}" --query 'VpcEndpoints[].State'
left "launch templates" ec2 describe-launch-templates "${mine[@]}" --query 'LaunchTemplates[].LaunchTemplateId'
[[ -z "$VPC" ]] || left "FIS network ACLs" ec2 describe-network-acls --filters "Name=vpc-id,Values=$VPC" Name=tag:managedByFIS,Values=true --query 'NetworkAcls[].NetworkAclId'
left cluster aws eks describe-cluster --name "$NAME" --region "$AWS_REGION" --query cluster.status --output text
left repository aws ecr describe-repositories --repository-names "$NAME" --region "$AWS_REGION" --query 'repositories[].repositoryName' --output text
left "OpenSearch repository" aws ecr describe-repositories --repository-names "$NAME-opensearch" --region "$AWS_REGION" --query 'repositories[].repositoryName' --output text
left queue aws sqs get-queue-url --queue-name "$NAME" --region "$AWS_REGION" --query QueueUrl --output text
left "guard queue" aws sqs get-queue-url --queue-name "$NAME-guard" --region "$AWS_REGION" --query QueueUrl --output text
left table aws dynamodb describe-table --table-name "$NAME-ledger" --region "$AWS_REGION" --query Table.TableStatus --output text
left "flow logs" ec2 describe-flow-logs --filter "Name=tag:Project,Values=$NAME" --query 'FlowLogs[].FlowLogId'
left alarms aws cloudwatch describe-alarms --alarm-name-prefix "$NAME" --region "$AWS_REGION" --query 'MetricAlarms[].AlarmName' --output text
left "event rules" aws events list-rules --name-prefix zsl- --region "$AWS_REGION" --query 'Rules[].Name' --output text
left "IAM roles" aws iam list-roles --query "Roles[?starts_with(RoleName, '$NAME-')].RoleName" --output text
left "IAM policies" aws iam list-policies --scope Local --query "Policies[?starts_with(PolicyName, '$NAME-')].PolicyName" --output text
left "instance profiles" aws iam list-instance-profiles --query "InstanceProfiles[?starts_with(InstanceProfileName, '$NAME')].InstanceProfileName" --output text
left "FIS templates" aws fis list-experiment-templates --region "$AWS_REGION" --query "experimentTemplates[?tags.Project=='$NAME'].id" --output text
left "running FIS experiments" aws fis list-experiments --region "$AWS_REGION" --query "experiments[?tags.Project=='$NAME' && contains(['pending', 'initiating', 'running', 'stopping'], state.status)].id" --output text
left "log groups" aws logs describe-log-groups --region "$AWS_REGION" --query "logGroups[?contains(logGroupName, '$NAME')].logGroupName" --output text
left buckets aws s3api list-buckets --query "Buckets[?starts_with(Name, '$NAME-')].Name" --output text
left "anything else with the tag" tagged
[[ ! -f "$WORK/left" ]]
}
for n in 1 2 3 4 5 6 7 8 9 10; do
  if check; then finish; log "nothing left"; exit 0; fi
  log "not clean yet ($n of 10)"; [[ $n == 10 || ${#FAILED[@]} != 0 ]] && break; sleep 30   # after a failed step waiting does not help
done
fail "AWS still has resources, see LEFT above"; finish
