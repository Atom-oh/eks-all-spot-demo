#!/usr/bin/env bash
# Everything part 2 adds to the lab of scripts/01-infra.sh, 02-tunnel.sh and 03-platform.sh. deploy.sh up | down
cd "$(dirname "$0")"; source ../scripts/lib.sh; lab_env; set -u
export LOC_IMAGE="$IMAGE:${LOC_TAG:-loc1}" NS Z ZONE
tf() { terraform -chdir=terraform "$@" -var "region=$AWS_REGION" -var "name=$NAME" -var "subnet_ids={a=\"$SUBNET_A\",b=\"$SUBNET_B\",c=\"$SUBNET_C\"}"; }
if [[ "${1:-up}" == down ]]; then
  kubectl delete ns mesh plain --ignore-not-found || true
  tf destroy -auto-approve -input=false | tail -1; exit
fi
terraform -chdir=terraform init -input=false >/dev/null; tf apply -auto-approve -input=false | grep -E 'Apply complete|Error'
( cd app && CGO_ENABLED=0 GOOS=linux GOARCH=arm64 go build -trimpath -ldflags='-s -w' -o locality . )
export DOCKER_CONFIG="$WORK/docker"; mkdir -p "$DOCKER_CONFIG"
aws ecr get-login-password --region "$AWS_REGION" | docker login --username AWS --password-stdin "${IMAGE%%/*}" >/dev/null 2>&1
aws ecr describe-images --region "$AWS_REGION" --repository-name "$NAME" --image-ids "imageTag=${LOC_TAG:-loc1}" >/dev/null 2>&1 || { docker build -q --platform linux/arm64 -t "$LOC_IMAGE" app; docker push -q "$LOC_IMAGE"; }
# the shared Prometheus only keeps the namespaces of part 1
PROM_HASH="$(sha256sum ../platform/prometheus.yaml | cut -c1-8)-loc"; export PROM_HASH
render ../platform/prometheus.yaml | sed 's/regex: web|signals|fare,/regex: web|signals|fare|mesh|plain,/' | kubectl apply -f - >/dev/null
kubectl apply -f manifests/base.yaml
# the clients only take a rate from someone who knows this key; it stays the same when deploy.sh runs again
for NS in mesh plain; do kubectl get secret control -n "$NS" >/dev/null 2>&1 || openssl rand -hex 24 | tr -d '\n' | kubectl create secret generic control -n "$NS" --from-file=key=/dev/stdin; done
for NS in mesh plain; do for Z in a b c; do v="ZONE_${Z^^}"; ZONE="${!v}"; envsubst '${NS} ${Z} ${ZONE} ${LOC_IMAGE}' <manifests/zone.yaml | kubectl apply -f -; kubectl scale deploy "web-$Z" -n "$NS" --replicas=3; done; done
for NS in mesh plain; do kubectl wait deploy --all -n "$NS" --for=condition=Available --timeout=300s; done
