#!/usr/bin/env bash
# kind with three "zones" and the same controllers as on EKS. Its kubeconfig stays in .work.
set -euo pipefail
cd "$(dirname "$0")"; mkdir -p .work; export KUBECONFIG="$PWD/.work/kubeconfig"
NAME=kro-app; KNODE=kindest/node:v1.37.0@sha256:a1ed56cfb0e7b93589bdf97c8cd566405a265939e3620fc4f5de89adff580ae5
KARPENTER=1.15.5 KRO=0.10.0 KEDA=2.21.2 ROLLOUTS=v1.11.0 ISTIO=1.32.2 PROM=prom/prometheus:v3.17.0
if [[ "${1:-}" == down ]]; then kind delete cluster --name $NAME; exit; fi
images() { ../image.sh ../../app app spot-app:v1; for t in v2 v3-bad v4-late v5; do docker tag spot-app:v1 spot-app:$t; done
  ../image.sh ../../04-crd-controller reclaim-policy reclaim-policy:part4; ../image.sh ../controller zone-rollout zone-rollout:part5; }
images & P=$!
docker image inspect $PROM >/dev/null 2>&1 || docker pull -q $PROM &
kind get clusters | grep -qx $NAME || kind create cluster --name $NAME --config ${CONFIG:-cluster.yaml} --image $KNODE --wait 120s
wait $P; wait
kind load docker-image --name $NAME spot-app:{v1,v2,v3-bad,v4-late,v5} reclaim-policy:part4 zone-rollout:part5 $PROM
kubectl taint node -l zonal.lab/pool=system node-role.kubernetes.io/control-plane- >/dev/null 2>&1 || true
helm template k oci://public.ecr.aws/karpenter/karpenter-crd --version $KARPENTER | kubectl apply --server-side -f - >/dev/null
kubectl apply --server-side -f https://raw.githubusercontent.com/istio/istio/1.32.2/manifests/charts/base/files/crd-all.gen.yaml >/dev/null   # the types only, there is no mesh here
kubectl create ns argo-rollouts --dry-run=client -o yaml | kubectl apply -f -
curl -fsSL "https://github.com/argoproj/argo-rollouts/releases/download/$ROLLOUTS/install.yaml" | kubectl apply -n argo-rollouts --server-side -f - >/dev/null
helm repo add kedacore https://kedacore.github.io/charts >/dev/null; helm repo update kedacore >/dev/null
helm upgrade --install keda kedacore/keda --version $KEDA -n keda --create-namespace >/dev/null &
helm upgrade --install kro oci://registry.k8s.io/kro/charts/kro --version $KRO -n kro --create-namespace >/dev/null &
wait
kubectl apply -f support.yaml -f ../../04-crd-controller/config/crd.yaml -f ../config/crd.yaml
sed 's#${CONTROLLER_IMAGE}#reclaim-policy:part4#; s#${GUARD_QUEUE_URL}##' ../../04-crd-controller/config/controller.yaml | kubectl apply -f -
sed 's#${ROLLOUT_IMAGE}#zone-rollout:part5#' ../config/controller.yaml | kubectl apply -f -
kubectl wait --for=condition=Established crd/{reclaimpolicies,zonerollouts}.demo.lab crd/{rollouts,analysistemplates}.argoproj.io crd/scaledobjects.keda.sh crd/virtualservices.networking.istio.io
kubectl apply -f ../kro/spotapp-rgd.yaml
kubectl wait rgd/spotapp --for=jsonpath='{.status.state}'=Active --timeout=120s
kubectl wait deploy --all -A --for=condition=Available --timeout=180s

"$PWD/old.sh"
