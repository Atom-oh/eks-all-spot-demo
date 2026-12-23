#!/usr/bin/env bash
# Build once, push under several tags: the tag becomes VERSION, and "bad" / "slow" in it make the server misbehave.
source "$(dirname "$0")/lib.sh"; lab_env; cd "$ROOT/app"
CGO_ENABLED=0 GOOS=linux GOARCH=arm64 go build -trimpath -ldflags='-s -w' -o app .
install -m 644 "${CA_BUNDLE:-/etc/ssl/certs/ca-bundle.crt}" ca-certificates.crt
export DOCKER_CONFIG="$WORK/docker"; mkdir -p "$DOCKER_CONFIG"
aws ecr get-login-password --region "$AWS_REGION" | docker login --username AWS --password-stdin "${IMAGE%%/*}" >/dev/null 2>&1
docker build -q --platform linux/arm64 -t "$IMAGE:v1" .
# Tags are immutable: a push of an existing one fails, and that has to stop the script (a bare "wait" would hide it).
pids=(); for t in ${TAGS:-v1 v2 v3-bad v4-slow v5 tools}; do docker tag "$IMAGE:v1" "$IMAGE:$t"; docker push -q "$IMAGE:$t" & pids+=($!); done
for p in "${pids[@]}"; do wait "$p"; done
