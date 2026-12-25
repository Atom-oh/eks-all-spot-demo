#!/usr/bin/env bash
# The images of part 5 in the registry of the cluster. The versions of the application are one image under several tags.
source scripts/lib.sh; lab_env; b=05-kro-app/image.sh
export DOCKER_CONFIG="$WORK/docker"; mkdir -p "$DOCKER_CONFIG"
aws ecr get-login-password --region "$AWS_REGION" | docker login --username AWS --password-stdin "${IMAGE%%/*}" >/dev/null 2>&1
$b app app "$IMAGE:v1"; for t in v2 v3-bad v4-late; do docker tag "$IMAGE:v1" "$IMAGE:$t"; done
$b 04-crd-controller reclaim-policy "$IMAGE:reclaim-policy"; $b 05-kro-app/controller zone-rollout "$IMAGE:zone-rollout"
for t in v1 v2 v3-bad v4-late reclaim-policy zone-rollout; do docker push -q "$IMAGE:$t"; done
