#!/usr/bin/env bash
# Remove everything this sample created and prove it. Nothing without the Project tag or outside the Terraform state is touched.
source "$(dirname "$0")/lib.sh"; lab_env
VPC="$(terraform -chdir="$TF" output -raw vpc_id)"; NAT="$(terraform -chdir="$TF" output -raw nat_gateway_id)"
ec2() { aws ec2 "$@" --region "$AWS_REGION" --output text; }
mine=(--filters "Name=tag:Project,Values=$NAME")
if kubectl get --raw /readyz >/dev/null 2>&1; then   # Karpenter must take its nodes away while it is still alive
  kubectl delete fareapp --all -n fare --ignore-not-found --timeout=120s || true
  kubectl delete zonalservice --all -n fare --ignore-not-found --timeout=120s || true
  kubectl delete ns fare --ignore-not-found --wait=false || true
  kubectl delete webapp --all -n web --ignore-not-found --timeout=120s || true
  kubectl delete ns web signals --ignore-not-found --wait=false || true
  kubectl get ns search >/dev/null 2>&1 && { "$ROOT/scripts/07-search.sh" down || true; }
  kubectl delete nodepool --all --ignore-not-found --timeout=300s || true
  kubectl delete ec2nodeclass --all --ignore-not-found --timeout=120s || true
fi
left="$(ec2 describe-instances "${mine[@]}" "Name=tag-key,Values=karpenter.sh/nodepool" "Name=instance-state-name,Values=pending,running,stopping,shutting-down" --query 'Reservations[].Instances[].InstanceId')"
if [[ -n "$left" ]]; then log "terminating Karpenter leftovers: $left"; ec2 terminate-instances --instance-ids $left >/dev/null; aws ec2 wait instance-terminated --region "$AWS_REGION" --instance-ids $left; fi
"$ROOT/scripts/02-tunnel.sh" stop || true
terraform -chdir="$TF" destroy -input=false -auto-approve | tee "$WORK/tf-destroy.log" | grep -E 'Destroy complete|Error' || true

if [[ -n "$(terraform -chdir="$ROOT/terraform/ipv6" state list 2>/dev/null)" ]]; then
  others="$(ec2 describe-subnets --filters "Name=vpc-id,Values=$VPC" --query 'Subnets[?Ipv6CidrBlockAssociationSet[?Ipv6CidrBlockState.State==`associated`]].SubnetId')"
  if [[ -n "$others" ]]; then log "IPv6 range NOT removed, other subnets use it: $others"
  else terraform -chdir="$ROOT/terraform/ipv6" destroy -input=false -auto-approve | grep -E 'Destroy complete|Error' || true; fi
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
rm -f "$WORK/left"
left instances ec2 describe-instances "${mine[@]}" "Name=instance-state-name,Values=pending,running,stopping,stopped,shutting-down" --query 'Reservations[].Instances[].InstanceId'
left volumes ec2 describe-volumes "${mine[@]}" --query 'Volumes[].VolumeId'
left subnets ec2 describe-subnets "${mine[@]}" --query 'Subnets[].SubnetId'
left "network interfaces" ec2 describe-network-interfaces "${mine[@]}" --query 'NetworkInterfaces[].NetworkInterfaceId'
left "elastic IPs" ec2 describe-addresses "${mine[@]}" --query 'Addresses[].AllocationId'
left "NAT gateway" ec2 describe-nat-gateways --filter "Name=nat-gateway-id,Values=$NAT" "Name=state,Values=pending,available,deleting,failed" --query 'NatGateways[].State'
left "route tables" ec2 describe-route-tables "${mine[@]}" --query 'RouteTables[].RouteTableId'
left "routes to the NAT gateway" ec2 describe-route-tables --filters "Name=route.nat-gateway-id,Values=$NAT" --query 'RouteTables[].RouteTableId'
left "route tables of the NAT gateway" ec2 describe-route-tables --filters "Name=association.gateway-id,Values=$NAT" --query 'RouteTables[].RouteTableId'
left "security groups" ec2 describe-security-groups "${mine[@]}" --query 'SecurityGroups[].GroupId'
left endpoints ec2 describe-vpc-endpoints "${mine[@]}" --query 'VpcEndpoints[].State'
left "launch templates" ec2 describe-launch-templates "${mine[@]}" --query 'LaunchTemplates[].LaunchTemplateId'
left "FIS network ACLs" ec2 describe-network-acls --filters "Name=vpc-id,Values=$VPC" Name=tag:managedByFIS,Values=true --query 'NetworkAcls[].NetworkAclId'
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
left buckets aws s3api list-buckets --query "Buckets[?starts_with(Name, '$NAME-')].Name" --output text
left "tagging API" aws resourcegroupstaggingapi get-resources --region "$AWS_REGION" --tag-filters "Key=Project,Values=$NAME" --query 'ResourceTagMappingList[].ResourceARN' --output text
[[ -f "$WORK/left" ]] && { log "not clean yet"; exit 1; } || log "nothing left"
