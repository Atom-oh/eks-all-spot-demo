#!/usr/bin/env bash
# Controllers, all On-Demand on the system nodes and spread over the zones. Pinned versions.
source "$(dirname "$0")/lib.sh"; lab_env
P="$ROOT/platform"; ISTIO=1.32.2 ROLLOUTS=v1.11.0
command -v istioctl >/dev/null || { mkdir -p "$WORK/bin"; curl -fsSL "https://github.com/istio/istio/releases/download/$ISTIO/istioctl-$ISTIO-$(uname -s | tr A-Z a-z)-$(uname -m | sed 's/aarch64/arm64/;s/x86_64/amd64/').tar.gz" | tar xz -C "$WORK/bin"; }
helm repo add kedacore https://kedacore.github.io/charts >/dev/null
helm upgrade --install karpenter oci://public.ecr.aws/karpenter/karpenter --version 1.15.5 -n karpenter --create-namespace -f "$P/karpenter-values.yaml" \
  --set settings.clusterName="$NAME" --set settings.interruptionQueue="$QUEUE" >"$WORK/karpenter.log" &
helm upgrade --install kro oci://registry.k8s.io/kro/charts/kro --version 0.10.0 -n kro --create-namespace -f "$P/kro-values.yaml" >"$WORK/kro.log" &
helm upgrade --install keda kedacore/keda --version 2.21.2 -n keda --create-namespace -f "$P/keda-values.yaml" >"$WORK/keda.log" &
istioctl install -y -f "$P/istio.yaml" >"$WORK/istio.log" 2>&1 &
( kubectl create ns argo-rollouts --dry-run=client -o yaml | kubectl apply -f - ; curl -fsSL "https://github.com/argoproj/argo-rollouts/releases/download/$ROLLOUTS/install.yaml" | kubectl apply -n argo-rollouts --server-side -f - ) >"$WORK/rollouts.log" &
wait
kubectl patch deploy argo-rollouts -n argo-rollouts --type=merge -p '{"spec":{"replicas":2,"template":{"spec":{"nodeSelector":{"kubernetes.io/os":"linux","zonal.lab/pool":"system"},"topologySpreadConstraints":[{"maxSkew":1,"topologyKey":"topology.kubernetes.io/zone","whenUnsatisfiable":"ScheduleAnyway","labelSelector":{"matchLabels":{"app.kubernetes.io/name":"argo-rollouts"}}}]}}}}'
# Shared services must not cross zones either. A node in a dark zone can stay Ready (it reaches the API through the
# network interface EKS keeps in its own subnet), so its CoreDNS stays in the Service and swallows a third of all
# lookups. See measurements/eks/P-zone-a-inflight-2.json: 95 % failed in the two healthy zones.
kubectl patch svc kube-dns -n kube-system --type=merge -p '{"spec":{"trafficDistribution":"PreferSameZone"}}'
kubectl patch svc istiod -n istio-system --type=merge -p '{"spec":{"trafficDistribution":"PreferSameZone"}}'
PROM_HASH="$(sha256sum "$P/prometheus.yaml" | cut -c1-12)"; export PROM_HASH
render "$P/prometheus.yaml" | kubectl apply -f - >"$WORK/prometheus.log"
kubectl apply -f "$P/usage.yaml"   # after the namespace, which prometheus.yaml creates
render "$P/nodepools.yaml" | kubectl apply -f -
[[ "${GRAFANA:-}" ]] && kubectl apply -f "$P/grafana.yaml" || true
