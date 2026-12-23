#!/usr/bin/env bash
# The stateful half: OpenSearch with its search replicas on Spot. 07-search.sh up | park (no nodes, data stays) | wake | down
source "$(dirname "$0")/lib.sh"; lab_env; M="$ROOT/app-manifests/search"
N=(-n search); have() { kubectl get secret "$1" "${N[@]}" >/dev/null 2>&1; }
zones() { for Z in a b c; do v="ZONE_${Z^^}"; ZONE="${!v}"; export Z ZONE; render "$M/zone.yaml" | kubectl apply -f -; done; }
size() { for Z in a b c; do kubectl scale "${N[@]}" sts/data-$Z --replicas="$1"; kubectl scale "${N[@]}" deploy/search-$Z deploy/load-$Z --replicas="$2"; done; }
up() {
  export DOCKER_CONFIG="$WORK/docker"; mkdir -p "$DOCKER_CONFIG"
  aws ecr get-login-password --region "$AWS_REGION" | docker login --username AWS --password-stdin "${SEARCH_IMAGE%%/*}" >/dev/null 2>&1
  docker build -q --platform linux/arm64 -t "$SEARCH_IMAGE" "$ROOT/search"
  aws ecr describe-images --region "$AWS_REGION" --repository-name "$NAME-opensearch" --image-ids "imageTag=${SEARCH_IMAGE##*:}" >/dev/null 2>&1 || docker push -q "$SEARCH_IMAGE"
  render "$M/base.yaml" | kubectl apply -f -
  if ! have opensearch-tls; then   # one certificate for the nodes, signed by a CA whose key is thrown away; a year, then make new ones
    d="$(mktemp -d -p "$WORK")"; s=opensearch
    openssl req -x509 -newkey rsa:2048 -nodes -days 365 -subj "/O=zonal-spot-lab/CN=ca" -keyout "$d/ca.key" -out "$d/ca.crt" 2>/dev/null
    openssl req -newkey rsa:2048 -nodes -subj "/O=zonal-spot-lab/CN=node" -keyout "$d/tls.key" -out "$d/n.csr" 2>/dev/null
    openssl x509 -req -in "$d/n.csr" -CA "$d/ca.crt" -CAkey "$d/ca.key" -CAcreateserial -days 365 -out "$d/tls.crt" \
      -extfile <(printf 'subjectAltName=DNS:%s,DNS:%s.search.svc,DNS:%s.search.svc.cluster.local,DNS:localhost\nextendedKeyUsage=serverAuth,clientAuth' $s $s $s) 2>/dev/null
    kubectl create secret generic opensearch-tls "${N[@]}" --from-file="$d/ca.crt" --from-file="$d/tls.crt" --from-file="$d/tls.key"
    kubectl create secret generic opensearch-ca "${N[@]}" --from-file="$d/ca.crt"; rm -rf "$d"
  fi
  if ! have opensearch-users; then
    a="$(openssl rand -hex 20)"; p="$(openssl rand -hex 20)"; d="$(mktemp -d -p "$WORK")"
    hash() { docker run --rm -e P="$1" --entrypoint bash "$SEARCH_IMAGE" -c 'plugins/opensearch-security/tools/hash.sh -env P 2>/dev/null | tail -1'; }
    printf '_meta: {type: internalusers, config_version: 2}\nadmin: {hash: "%s", reserved: true}\napp: {hash: "%s"}\n' "$(hash "$a")" "$(hash "$p")" >"$d/internal_users.yml"
    kubectl create secret generic opensearch-users "${N[@]}" --from-file="$d/internal_users.yml" --from-file="$ROOT/search/roles.yml" --from-file="$ROOT/search/roles_mapping.yml"; rm -rf "$d"
    kubectl create secret generic opensearch-admin "${N[@]}" --from-literal=password="$a"; kubectl create secret generic opensearch-app "${N[@]}" --from-literal=password="$p"
  fi
  have control || kubectl create secret generic control "${N[@]}" --from-literal=key="$(openssl rand -hex 24)"
  kubectl create configmap opensearch "${N[@]}" --from-file="$ROOT/search/opensearch.yml" --dry-run=client -o yaml | kubectl apply -f -
  zones; wake
  python3 "$ROOT/bench/search.py" prepare
}
wake() { size 1 1; for Z in a b c; do kubectl rollout status "${N[@]}" sts/data-$Z --timeout=420s; kubectl rollout status "${N[@]}" deploy/search-$Z --timeout=420s; done; }
park() { size 0 0; }
down() {   # volumes first, while their driver is still there
  kubectl delete ns search --ignore-not-found --timeout=300s; kubectl delete nodepool search search-data --ignore-not-found --timeout=300s
  kubectl delete ec2nodeclass search --ignore-not-found --timeout=120s; kubectl delete storageclass gp3 --ignore-not-found
}
"${1:-up}"
