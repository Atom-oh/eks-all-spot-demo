#!/usr/bin/env bash
# The images of part 5, the controller of part 4 before and after the repair of its labels, and the probe.
source scripts/lib.sh; lab_env; b=05-kro-app/image.sh; FIX=ef801bd
05-kro-app/eks/images.sh; export DOCKER_CONFIG="$WORK/docker"
old="$(mktemp -d)"; trap 'rm -r "$old"' EXIT
git archive "$FIX^" 04-crd-controller | tar x -C "$old"
diff -r -x results "$old/04-crd-controller" 04-crd-controller | grep '^[<>]' || true   # what the two differ in
$b "$old/04-crd-controller" reclaim-policy "$IMAGE:reclaim-before"; $b 04-crd-controller reclaim-policy "$IMAGE:reclaim-after"; $b 05-kro-app/eks/cause/probe probe "$IMAGE:probe"
for t in reclaim-before reclaim-after probe; do docker push -q "$IMAGE:$t"; done
