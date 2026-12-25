#!/usr/bin/env bash
# Only needed when the default registry of Istio does not answer (it did not on 2026-12-25): the same release from the
# project's Docker Hub, kept in the registry of the cluster so that new nodes do not depend on Docker Hub.
source scripts/lib.sh; lab_env; V=1.32.2
export DOCKER_CONFIG="$WORK/docker"; mkdir -p "$DOCKER_CONFIG"
aws ecr get-login-password --region "$AWS_REGION" | docker login --username AWS --password-stdin "${IMAGE%%/*}" >/dev/null 2>&1
for i in pilot proxyv2; do
  docker pull -q --platform linux/arm64 "docker.io/istio/$i:$V"; docker tag "docker.io/istio/$i:$V" "$IMAGE:istio-$i-$V"; docker push -q "$IMAGE:istio-$i-$V"
done
istioctl install -y -f platform/istio.yaml --set values.pilot.image="$IMAGE:istio-pilot-$V" --set values.global.proxy.image="$IMAGE:istio-proxyv2-$V" --set values.global.proxy_init.image="$IMAGE:istio-proxyv2-$V"
kubectl patch svc istiod -n istio-system --type=merge -p '{"spec":{"trafficDistribution":"PreferSameZone"}}'
