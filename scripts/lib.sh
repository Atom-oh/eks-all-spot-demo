# Source this from every script. Never touches ~/.kube/config.
set -euo pipefail
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
export WORK="${WORK:-$HOME/.cache/zonal-spot-lab}"; mkdir -p "$WORK"
export KUBECONFIG="$WORK/kubeconfig" HELM_CACHE_HOME="$WORK/helm/cache" HELM_CONFIG_HOME="$WORK/helm/config"
export PATH="$WORK/bin:$PATH"
API_PORT="${API_PORT:-16443}"
# FAULTS=1 opens the crash switch of the booking service, for the tests only
export APP_TAG="${APP_TAG:-g3}" LOAD_TAG="${LOAD_TAG:-g4}" TOOLS_TAG="${TOOLS_TAG:-g3}" SEARCH_LOAD_TAG="${SEARCH_LOAD_TAG:-g5}" FAULTS="${FAULTS:-}"
TF="$ROOT/terraform/cluster"
# Every tag that a manifest pulls, once each. All of them are the same image; a tag only becomes the VERSION of the server.
image_tags() { printf '%s\n' v1 v2 v3-bad v4-slow v5 tools "$APP_TAG" "$LOAD_TAG" "$TOOLS_TAG" "$SEARCH_LOAD_TAG" | sort -u; }
log() { printf '[%s] %s\n' "$(date -u +%H:%M:%S)" "$*"; }
deploy_id() { printf '%s\n%s' "$(realpath "$TF")" "$1" | sha256sum | cut -c1-16; }   # deploy_id LINEAGE: this folder and this state; WORK can be shared
pid_file() {   # pid_file cost|tunnel: of this deployment only
  local l; l="$(terraform -chdir="$TF" state pull | python3 -c 'import json, sys; print(json.load(sys.stdin)["lineage"])')" || return 1
  echo "$WORK/$1-$(deploy_id "$l").pid"
}
lab_env() {   # everything the manifests need, read once from the Terraform state
  local o; o="$(terraform -chdir="$TF" output -json)"
  eval "$(python3 - "$o" "$TF/terraform.tfvars" <<'P'
import json, re, sys
o = {k: v["value"] for k, v in json.loads(sys.argv[1]).items()}; tf = open(sys.argv[2]).read()
v = {"NAME": o["name"], "AWS_REGION": o["region"], "ENDPOINT": o["cluster_endpoint"], "CLUSTER_CA": o["cluster_ca"], "ACCESS_ID": o["access_instance_id"],
     "NODE_ROLE": o["node_role_name"], "QUEUE": o["queue_name"], "IMAGE": o["ecr_url"], "FIS": json.dumps(o["fis"]), "NODE_FIS": json.dumps(o["node_fis"]), "TABLE": o["table"], "GUARD_QUEUE_URL": o["guard_queue_url"],
     "BUCKET": o.get("search_bucket", ""), "SEARCH_IMAGE": o.get("search_ecr_url", "") + ":3.10.1-s3", "SEARCH_FIS": o.get("search_fis", ""), "S3_BLOCKS": ", ".join('{ipBlock: {cidr: "%s"}}' % c for c in o.get("s3_cidrs", [])),
     "DDB_BLOCKS": ", ".join('{ipBlock: {cidr: "%s"}}' % c for c in o["dynamodb_cidrs"])}
for z, az in o["zones"].items(): v["ZONE_" + z.upper()] = az
for z, s in o["node_subnet_ids"].items(): v["SUBNET_" + z.upper()] = s
for z, c in re.findall(r'(?m)^\s*([a-c])\s*=\s*\{[^}]*cidr\s*=\s*"([^"]+)"', tf): v["CIDR_" + z.upper()] = c
print("\n".join(f"export {k}='{x}'" for k, x in v.items()))
P
)"
}
VARS='${NAME} ${NODE_ROLE} ${IMAGE} ${ZONE_A} ${ZONE_B} ${ZONE_C} ${CIDR_A} ${CIDR_B} ${CIDR_C} ${PROM_HASH} ${TABLE} ${GUARD_QUEUE_URL} ${DDB_BLOCKS} ${LOAD_TAG} ${SEARCH_LOAD_TAG} ${TOOLS_TAG} ${APP_TAG} ${FAULTS} ${SEARCH_IMAGE} ${BUCKET} ${AWS_REGION} ${S3_BLOCKS} ${Z} ${ZONE}'
render() { envsubst "$VARS" < "$1"; }   # only these names, so {{ $labels.zone }} in alert rules survives
