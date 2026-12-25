#!/usr/bin/env bash
# The controllers and clients of part 5 on the EKS cluster of part 1. Run from the root of the repository, after
#   scripts/01-infra.sh; 05-kro-app/eks/images.sh; scripts/02-tunnel.sh; scripts/03-platform.sh
# The application itself is not applied here: that is one SpotApp, and eks/run.py measures it.
source scripts/lib.sh; lab_env; P5=05-kro-app P4=04-crd-controller M=app-manifests/fare
export LOAD_TAG=v1 PROM_HASH=part5
# the queries of part 5 need the key of the zone as a label
render platform/prometheus.yaml | sed 's/^\( *\)- {source_labels: \[__meta_kubernetes_pod_label_role\], target_label: role}$/&\n\1- {source_labels: [__meta_kubernetes_pod_label_zone_key], target_label: zone_key}/' >"$WORK/prometheus5.yaml"
grep -q zone_key "$WORK/prometheus5.yaml" || { log "the label zone_key was not added"; exit 1; }
kubectl apply -f "$WORK/prometheus5.yaml" >"$WORK/prometheus5.log"
kubectl apply -f $P4/config/crd.yaml -f $P5/config/crd.yaml
render $M/base.yaml | kubectl apply -f -
kubectl apply -f $P5/eks/network.yaml
# Terraform gives the queue to the service account "guard" (part 1), so the controller of part 4 runs under that name
outside='annotations: {sidecar.istio.io/inject: "false"}'
sed "s#\${CONTROLLER_IMAGE}#$IMAGE:reclaim-policy#; s#\${GUARD_QUEUE_URL}#$GUARD_QUEUE_URL#; s#kind: ServiceAccount, name: reclaim-policy#kind: ServiceAccount, name: guard#; s#serviceAccountName: reclaim-policy#serviceAccountName: guard#; s#metadata: {labels: {app: reclaim-policy}}#metadata: {labels: {app: reclaim-policy}, $outside}#" $P4/config/controller.yaml | kubectl apply -f -
sed "s#\${ROLLOUT_IMAGE}#$IMAGE:zone-rollout#; s#metadata: {labels: {app: zone-rollout}}#metadata: {labels: {app: zone-rollout}, $outside}#" $P5/config/controller.yaml | kubectl apply -f -
render $M/load.yaml | kubectl apply -f -
kubectl wait --for=condition=Established crd/{reclaimpolicies,zonerollouts}.demo.lab --timeout=60s
kubectl apply -f $P5/kro/spotapp-rgd.yaml; kubectl wait rgd/spotapp --for=jsonpath='{.status.state}'=Active --timeout=120s
aws sqs set-queue-attributes --region "$AWS_REGION" --attributes DelaySeconds=60 \
  --queue-url "$(aws sqs get-queue-url --region "$AWS_REGION" --queue-name "$QUEUE" --query QueueUrl --output text)"
kubectl wait deploy --all -n fare --for=condition=Available --timeout=240s
kubectl wait deploy --all -n monitoring --for=condition=Available --timeout=240s
