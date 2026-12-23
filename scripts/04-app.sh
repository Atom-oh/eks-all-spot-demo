#!/usr/bin/env bash
# The application. Options are separate files on purpose: 04-app.sh [collector] [booster]
source "$(dirname "$0")/lib.sh"; lab_env
M="$ROOT/app-manifests"
kubectl apply -f "$ROOT/kro/webapp-rgd.yaml"; kubectl wait rgd/webapp --for=jsonpath='{.status.state}'=Active --timeout=60s
render "$M/base.yaml" | kubectl apply -f -
render "$M/analysis.yaml" | kubectl apply -f -
kubectl get virtualservice web -n web >/dev/null 2>&1 || kubectl apply -n web -f "$ROOT/kro/routing.yaml"   # once; afterwards it belongs to Rollouts
kubectl get webapp web -n web >/dev/null 2>&1 || render "$M/webapp.yaml" | kubectl apply --server-side --field-manager=people -f -
render "$M/load.yaml" | kubectl apply -f -
for o in "$@"; do
  [[ $o == collector ]] && kubectl create configmap fixtures -n signals --from-file="$ROOT/fixtures" --dry-run=client -o yaml | kubectl apply -f -
  render "$M/$o.yaml" | kubectl apply -f -
done
