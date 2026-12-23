#!/usr/bin/env bash
# kubectl for a private API endpoint: Session Manager port forwarding through the access host. start [zone to avoid] | stop
# EKS replaces the network interfaces of its API servers now and then (seen: two at once, within six minutes), so a small
# supervisor probes the tunnel and looks the address up again when it does not answer.
source "$(dirname "$0")/lib.sh"; lab_env
if [[ "${1:-}" == supervise ]]; then
  avoid="SUBNET_${2:-none}"; avoid="${avoid^^}"; n=0
  while :; do
    ips=($(aws ec2 describe-network-interfaces --region "$AWS_REGION" --filters "Name=description,Values=Amazon EKS $NAME" \
      --query 'reverse(sort_by(NetworkInterfaces,&Attachment.AttachTime))[].[SubnetId,PrivateIpAddress]' --output text | awk -v s="${!avoid:-x}" '$1 != s {print $2}')) || true
    [[ ${#ips[@]} -gt 0 ]] || { sleep 2; continue; }
    ip="${ips[$((n++ % ${#ips[@]}))]}"; echo "$(date -u +%T) connecting"
    setsid aws ssm start-session --region "$AWS_REGION" --target "$ACCESS_ID" --document-name AWS-StartPortForwardingSessionToRemoteHost \
      --parameters "host=$ip,portNumber=443,localPortNumber=$API_PORT" >/dev/null 2>&1 </dev/null &
    s=$!; trap 'kill -- -$s 2>/dev/null; exit 0' TERM; sleep 4; bad=0
    while (( bad < 3 )) && kill -0 $s 2>/dev/null; do
      if curl -ks -m 4 -o /dev/null "https://127.0.0.1:$API_PORT/readyz"; then bad=0; else bad=$((bad+1)); fi; sleep 2 & wait $!
    done
    echo "$(date -u +%T) lost"; kill -- -$s 2>/dev/null || true; sleep 1
  done
fi
if [[ -f "$WORK/tunnel.pid" ]]; then p="$(cat "$WORK/tunnel.pid")"; kill "$p" 2>/dev/null || true; kill -- -"$p" 2>/dev/null || true; rm -f "$WORK/tunnel.pid"; sleep 2; fi
[[ "${1:-start}" == stop ]] && exit 0
host="${ENDPOINT#https://}"
cat >"$KUBECONFIG" <<Y
apiVersion: v1
kind: Config
clusters: [{name: lab, cluster: {server: "https://127.0.0.1:$API_PORT", tls-server-name: "$host", certificate-authority-data: "$CLUSTER_CA"}}]
contexts: [{name: lab, context: {cluster: lab, user: me}}]
current-context: lab
users: [{name: me, user: {exec: {apiVersion: client.authentication.k8s.io/v1beta1, command: aws, args: [eks, get-token, --region, "$AWS_REGION", --cluster-name, "$NAME"]}}}]
Y
chmod 600 "$KUBECONFIG"
setsid "$0" supervise "${2:-none}" >"$WORK/tunnel.log" 2>&1 </dev/null &
echo $! >"$WORK/tunnel.pid"
for _ in $(seq 60); do kubectl --request-timeout=4s get --raw /readyz >/dev/null 2>&1 && { log "API reachable"; exit 0; }; sleep 1; done
log "no answer, see $WORK/tunnel.log"; exit 1
