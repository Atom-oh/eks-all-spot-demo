#!/usr/bin/env bash
# The fare sale application (plan C). 04-fare.sh [seconds that Karpenter's own queue is late, default 60]
source "$(dirname "$0")/lib.sh"; lab_env
M="$ROOT/app-manifests/fare"
kubectl apply -f "$ROOT/kro/zonal-service-rgd.yaml"; kubectl wait rgd/zonalservice --for=jsonpath='{.status.state}'=Active --timeout=60s
render "$M/base.yaml" | kubectl apply -f -
kubectl get secret gate -n fare >/dev/null 2>&1 || kubectl create secret generic gate -n fare --from-literal=key="$(openssl rand -hex 24)" --from-literal=control="$(openssl rand -hex 24)"   # tickets; switches that change something
kubectl apply -f "$M/mesh.yaml"
kubectl get pdb query-a -n fare >/dev/null 2>&1 || kubectl apply -f "$M/budgets.yaml"
for f in guard gate rumour services load ${RECORDER:+recorder room}; do render "$M/$f.yaml" | kubectl apply -f -; done
# The guard hears about an interruption at once; Karpenter hears the same later and drains the node if the guard has not.
# The Terraform module has no input for this. With 0 Karpenter reacts alone, so use 0 when the guard is not installed.
aws sqs set-queue-attributes --region "$AWS_REGION" --attributes DelaySeconds="${1:-60}" \
  --queue-url "$(aws sqs get-queue-url --region "$AWS_REGION" --queue-name "$QUEUE" --query QueueUrl --output text)"
