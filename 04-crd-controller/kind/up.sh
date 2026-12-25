#!/usr/bin/env bash
# A kind cluster with everything the test needs. Its kubeconfig stays in .work and never touches ~/.kube/config.
set -euo pipefail
cd "$(dirname "$0")"; mkdir -p .work; export KUBECONFIG="$PWD/.work/kubeconfig"
NAME=reclaim-policy; ROOT=../..
KARPENTER=1.15.5 KNODE=kindest/node:v1.37.0@sha256:a1ed56cfb0e7b93589bdf97c8cd566405a265939e3620fc4f5de89adff580ae5
if [[ "${1:-}" == down ]]; then kind delete cluster --name $NAME; exit; fi
CA="${CA_BUNDLE:-/etc/ssl/certs/ca-certificates.crt}"; [[ -f "$CA" ]] || CA=/etc/pki/tls/certs/ca-bundle.crt
image() {   # image DIR BINARY TAG
  local d; d="$(mktemp -d)"; ( cd "$1" && CGO_ENABLED=0 GOOS=linux go build -trimpath -ldflags='-s -w' -o "$d/$2" . )
  cp "$1/Dockerfile" "$d"; cp "$CA" "$d/ca-certificates.crt"; docker build -q -t "$3" "$d"; rm -r "$d"
}
image $ROOT/app app spot-app:part1 &
image .. reclaim-policy reclaim-policy:part4 &
docker image inspect motoserver/moto:5.1.22 >/dev/null 2>&1 || docker pull -q motoserver/moto:5.1.22 &
kind get clusters | grep -qx $NAME || kind create cluster --name $NAME --config cluster.yaml --image $KNODE --wait 120s
wait
kind load docker-image --name $NAME spot-app:part1 reclaim-policy:part4 motoserver/moto:5.1.22
kubectl taint node -l zonal.lab/pool=system node-role.kubernetes.io/control-plane- >/dev/null 2>&1 || true
helm template k oci://public.ecr.aws/karpenter/karpenter-crd --version $KARPENTER | kubectl apply --server-side -f - >/dev/null
kubectl create ns fare --dry-run=client -o yaml | kubectl apply -f -
kubectl apply -f ../config/crd.yaml; kubectl wait --for=condition=Established crd/reclaimpolicies.demo.lab crd/nodepools.karpenter.sh
kubectl apply -f app.yaml; kubectl rollout status deploy/load deploy/sqs -n fare --timeout=120s
