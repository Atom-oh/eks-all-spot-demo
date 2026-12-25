#!/usr/bin/env bash
# Build the controller image again and load it into the running kind cluster.
set -euo pipefail; cd "$(dirname "$0")"
d="$(mktemp -d)"; ( cd .. && CGO_ENABLED=0 GOOS=linux go build -trimpath -ldflags='-s -w' -o "$d/reclaim-policy" . )
CA="${CA_BUNDLE:-/etc/ssl/certs/ca-certificates.crt}"; cp ../Dockerfile "$d"; cp "$CA" "$d/ca-certificates.crt"
docker build -q -t reclaim-policy:part4 "$d"; rm -r "$d"; kind load docker-image --name reclaim-policy reclaim-policy:part4
