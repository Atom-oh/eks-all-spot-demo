#!/usr/bin/env bash
# The design that is already in this repository (kro/fare-app-rgd.yaml, app/ship.go), unchanged, for comparison. Two things
# around it are different here: there is no mesh, so its canary analysis is a stand-in that always passes, and Services come
# from this file. The promoter Job, which is what the comparison is about, and the guard, which writes the first version of
# every zone, are the original.
set -euo pipefail; cd "$(dirname "$0")"; export KUBECONFIG="$PWD/.work/kubeconfig"
kubectl apply -f ../../kro/zonal-service-rgd.yaml; kubectl wait rgd/zonalservice --for=jsonpath='{.status.state}'=Active --timeout=60s
kubectl apply -f ../../kro/fare-app-rgd.yaml; kubectl wait rgd/fareapp --for=jsonpath='{.status.state}'=Active --timeout=60s
{ python3 - <<'P'
docs = open("../../app-manifests/fare/canary.yaml").read().replace("${IMAGE}:${TOOLS_TAG}", "spot-app:v1").split("\n---\n")
docs += open("../../app-manifests/fare/guard.yaml").read().replace("${IMAGE}:${TOOLS_TAG}", "spot-app:v1").replace("${GUARD_QUEUE_URL}", "").replace("DoNotSchedule", "ScheduleAnyway").split("\n---\n")
print("\n---\n".join(x for x in docs if "name: fare-canary" not in x))
P
cat <<'Y'
---
apiVersion: argoproj.io/v1alpha1
kind: AnalysisTemplate
metadata: {name: fare-canary, namespace: fare}
spec:
  args: [{name: version}, {name: svc}]
  metrics: [{name: stand-in, count: 3, interval: 5s, successCondition: "result[0] == 0", provider: {prometheus: {address: "http://prometheus.monitoring:9090", query: vector(0)}}}]
---
apiVersion: v1
kind: ServiceAccount
metadata: {name: guard, namespace: fare}
---
apiVersion: v1
kind: Secret
metadata: {name: gate, namespace: fare}
stringData: {key: only-for-kind, control: only-for-kind}
---
apiVersion: v1
kind: Service
metadata: {name: query, namespace: fare}
spec: {selector: {app: fare, svc: query}, ports: [{port: 80, targetPort: 8080}]}
---
apiVersion: v1
kind: Service
metadata: {name: book, namespace: fare}
spec: {selector: {app: fare, svc: book}, ports: [{port: 80, targetPort: 8080}]}
Y
} > .work/old-support.yaml
