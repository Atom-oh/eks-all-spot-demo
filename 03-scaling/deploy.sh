#!/usr/bin/env bash
# Everything part 3 adds to the lab of scripts/01-infra.sh, 02-tunnel.sh and 03-platform.sh.
#   deploy.sh image | aurora | servers | users | search | down
# "users" comes before scripts/07-search.sh up, "search" after it. "down" comes before scripts/99-down.sh and proves that nothing of Aurora is left.
cd "$(dirname "$0")"; source ../scripts/lib.sh; lab_env; set -u
TAG="${SCALING_TAG:-sc1}"; export SCALING_IMAGE="$IMAGE:$TAG"
CLUSTER="$NAME-aurora"; R=(--region "$AWS_REGION" --output text)
tf() { local c="$1"; shift; terraform -chdir=terraform "$c" "$@" -input=false -var "region=$AWS_REGION" -var "name=$NAME" -var "vpc_id=$(terraform -chdir="$TF" output -raw vpc_id)" -var "subnet_ids={a=\"$SUBNET_A\",b=\"$SUBNET_B\",c=\"$SUBNET_C\"}" -var "zones={a=\"$ZONE_A\",b=\"$ZONE_B\",c=\"$ZONE_C\"}"; }
secret() { kubectl get secret "$2" -n "$1" >/dev/null 2>&1 || openssl rand -hex 24 | tr -d '\n' | kubectl create secret generic "$2" -n "$1" --from-file="$3=/dev/stdin"; }

image() {
  curl -fsS -o app/rds-ca.pem https://truststore.pki.rds.amazonaws.com/global/global-bundle.pem
  ( cd app && CGO_ENABLED=0 GOOS=linux GOARCH=arm64 go build -trimpath -ldflags='-s -w' -o scaling . )
  export DOCKER_CONFIG="$WORK/docker"; mkdir -p "$DOCKER_CONFIG"
  aws ecr get-login-password --region "$AWS_REGION" | docker login --username AWS --password-stdin "${IMAGE%%/*}" >/dev/null 2>&1
  docker build -q --platform linux/arm64 -t "$SCALING_IMAGE" app; docker push -q "$SCALING_IMAGE"
}
base() { kubectl apply -f manifests/base.yaml; secret scaling control key; secret scaling db-app password; }
SPREAD_SOFT='topologySpreadConstraints: [{maxSkew: 1, topologyKey: kubernetes.io/hostname, whenUnsatisfiable: ScheduleAnyway, labelSelector: {matchLabels: {part: server}}}]'
ALONE='affinity: {podAntiAffinity: {requiredDuringSchedulingIgnoredDuringExecution: [{labelSelector: {matchLabels: {part: server}}, topologyKey: kubernetes.io/hostname}]}}'
server() {   # server NAME JOB POOL_LABEL RESOURCES SPREAD ENV
  APP="$1" JOB="$2" POOL_LABEL="$3" RESOURCES="$4" SPREAD="$5" ENV="$6" envsubst '${APP} ${JOB} ${POOL_LABEL} ${RESOURCES} ${SPREAD} ${ENV} ${SCALING_IMAGE}' <manifests/server.yaml | kubectl apply -f -
}
aurora() {
  base; secret scaling db-master password   # made here once; the seed job is the only other thing that ever reads it
  terraform -chdir=terraform init -input=false >/dev/null
  TF_VAR_master_password="$(kubectl get secret db-master -n scaling -o jsonpath='{.data.password}' | base64 -d)" tf apply -auto-approve | grep -E 'Apply complete|Error'
  DB_WRITER="$(terraform -chdir=terraform output -raw writer)" DB_READER="$(terraform -chdir=terraform output -raw reader)"; export DB_WRITER DB_READER
  kubectl delete job seed -n scaling --ignore-not-found; envsubst '${SCALING_IMAGE} ${DB_WRITER}' <manifests/seed.yaml | kubectl apply -f -
  kubectl wait job/seed -n scaling --for=condition=complete --timeout=900s; kubectl logs job/seed -n scaling
  server db db scaling '{requests: {cpu: 250m, memory: 64Mi}, limits: {memory: 256Mi}}' "$SPREAD_SOFT" "- {name: DB_HOST, value: \"$DB_WRITER\"}
            - {name: DB_PASSWORD, valueFrom: {secretKeyRef: {name: db-app, key: password}}}
            - {name: POOL, value: \"15\"}
            - {name: READY_NEEDS_DB, value: \"\"}"
  envsubst '${SCALING_IMAGE} ${DB_READER}' <manifests/reader.yaml | kubectl apply -f -
}
servers() {
  base; local rounds="- {name: ROUNDS, value: \"${ROUNDS:-10000}\"}" lim='{requests: {cpu: "1", memory: 64Mi}, limits: {cpu: "1", memory: 256Mi}}' p s
  # the shared Prometheus only keeps the namespaces of part 1
  PROM_HASH="$(sha256sum ../platform/prometheus.yaml | cut -c1-8)-sc"; export PROM_HASH
  render ../platform/prometheus.yaml | sed 's/regex: web|signals|fare,/regex: web|signals|fare|scaling,/' | kubectl apply -f - >/dev/null
  server free cpu scaling '{requests: {cpu: "1", memory: 64Mi}, limits: {memory: 256Mi}}' "$ALONE" "$rounds"
  server limit cpu scaling "$lim" "$ALONE" "$rounds"
  for p in 1 4; do server "limit-p$p" cpu scaling "$lim" "$ALONE" "$rounds
            - {name: GOMAXPROCS, value: \"$p\"}"; done
  for s in by-cpu by-inflight; do server $s cpu scaling "$lim" "$SPREAD_SOFT" "$rounds"; done
}
users() {   # what 07-search.sh up would make, and one user more: the probe may look at everything and search only the index "warm"
  export DOCKER_CONFIG="$WORK/docker"; local a p o d i="$SEARCH_IMAGE"; docker image inspect "$i" >/dev/null 2>&1 || docker build -q --platform linux/arm64 -t "$i" ../search
  kubectl create ns search --dry-run=client -o yaml | kubectl apply -f -; kubectl get secret opensearch-users -n search >/dev/null 2>&1 && return 0
  a="$(openssl rand -hex 20)" p="$(openssl rand -hex 20)" o="$(openssl rand -hex 20)" d="$(mktemp -d -p "$WORK")"
  hash() { P="$1" docker run --rm -e P --entrypoint bash "$i" -c 'plugins/opensearch-security/tools/hash.sh -env P 2>/dev/null | tail -1'; }
  printf '_meta: {type: internalusers, config_version: 2}\nadmin: {hash: "%s", reserved: true}\napp: {hash: "%s"}\nprobe: {hash: "%s"}\n' "$(hash "$a")" "$(hash "$p")" "$(hash "$o")" >"$d/internal_users.yml"
  { cat ../search/roles.yml; printf '\nscaling_probe:\n  cluster_permissions: ["cluster:monitor/*"]\n  index_permissions:\n    - {index_patterns: [offers, warm], allowed_actions: ["indices:monitor/*"]}\n    - {index_patterns: [warm], allowed_actions: [read]}\n'; } >"$d/roles.yml"
  { cat ../search/roles_mapping.yml; printf '\nscaling_probe: {users: [probe]}\n'; } >"$d/roles_mapping.yml"
  kubectl create secret generic opensearch-users -n search --from-file="$d"; rm -rf "$d"
  local n v; for n in admin app probe; do case $n in admin) v="$a";; app) v="$p";; probe) v="$o";; esac; printf %s "$v" | kubectl create secret generic "opensearch-$n" -n search --from-file=password=/dev/stdin; done
}
search() {
  envsubst '${SCALING_IMAGE}' <manifests/search.yaml | kubectl apply -f -
  kubectl rollout status deploy/probe -n search --timeout=180s
}
down() {
  kubectl delete scaledobject --all -n scaling --ignore-not-found --timeout=60s || true; kubectl delete scaledobject --all -n search --ignore-not-found --timeout=60s || true
  kubectl delete ns scaling --ignore-not-found --timeout=300s || true; kubectl delete nodepool scaling --ignore-not-found --timeout=300s || true
  kubectl delete deploy probe -n search --ignore-not-found || true; kubectl delete svc usage -n monitoring --ignore-not-found || true
  # first the policy, or it would add readers again; then the readers it made, found by their cluster and not by their name
  aws application-autoscaling deregister-scalable-target "${R[@]}" --service-namespace rds --scalable-dimension rds:cluster:ReadReplicaCount --resource-id "cluster:$CLUSTER" 2>/dev/null || true
  local own i; own=" $NAME-aurora-writer $NAME-aurora-reader "
  for i in $(aws rds describe-db-instances "${R[@]}" --query "DBInstances[?DBClusterIdentifier=='$CLUSTER'].DBInstanceIdentifier"); do
    [[ "$own" == *" $i "* ]] || { log "removing $i"; aws rds delete-db-instance "${R[@]}" --db-instance-identifier "$i" --skip-final-snapshot --query DBInstance.DBInstanceStatus || true; aws rds wait db-instance-deleted --region "$AWS_REGION" --db-instance-identifier "$i"; }
  done
  terraform -chdir=terraform init -input=false >/dev/null; TF_VAR_master_password=unused tf destroy -auto-approve | grep -E 'Destroy complete|Error' || true
  left
}
left() {   # deleting is not deleted: everything has to be really gone
  local n=0 bad; look() { local o; o="$("${@:2}" 2>&1)" || { [[ "$o" == *NotFound* ]] && o="" || o="NOT CHECKED: $o"; }; [[ -z "$o" || "$o" == None ]] || { echo "  LEFT $1: $o"; bad=1; }; }
  while :; do bad=0
    look "Aurora clusters" aws rds describe-db-clusters "${R[@]}" --query "DBClusters[?DBClusterIdentifier=='$CLUSTER'].[DBClusterIdentifier,Status]"
    look "Aurora instances" aws rds describe-db-instances "${R[@]}" --query "DBInstances[?DBClusterIdentifier=='$CLUSTER'].[DBInstanceIdentifier,DBInstanceStatus]"
    look "cluster snapshots" aws rds describe-db-cluster-snapshots "${R[@]}" --query "DBClusterSnapshots[?DBClusterIdentifier=='$CLUSTER'].DBClusterSnapshotIdentifier"
    look "automated backups" aws rds describe-db-cluster-automated-backups "${R[@]}" --query "DBClusterAutomatedBackups[?DBClusterIdentifier=='$CLUSTER'].[DBClusterIdentifier,Status]"
    look "subnet group" aws rds describe-db-subnet-groups "${R[@]}" --query "DBSubnetGroups[?DBSubnetGroupName=='$CLUSTER'].DBSubnetGroupName"
    look "parameter group" aws rds describe-db-cluster-parameter-groups "${R[@]}" --query "DBClusterParameterGroups[?DBClusterParameterGroupName=='$CLUSTER'].DBClusterParameterGroupName"
    look "security group" aws ec2 describe-security-groups "${R[@]}" --filters "Name=group-name,Values=$CLUSTER" --query 'SecurityGroups[].GroupId'
    look "scaling target" aws application-autoscaling describe-scalable-targets "${R[@]}" --service-namespace rds --query "ScalableTargets[?ResourceId=='cluster:$CLUSTER'].ResourceId"
    look "alarms" aws cloudwatch describe-alarms "${R[@]}" --alarm-name-prefix "TargetTracking-cluster:$CLUSTER" --query 'MetricAlarms[].AlarmName'
    (( bad )) || { log "nothing of Aurora is left"; return 0; }
    (( ++n < 20 )) || { log "NOT CLEAN"; return 1; }; sleep 30
  done
}
"${1:?image, aurora, servers, users, search or down}"
