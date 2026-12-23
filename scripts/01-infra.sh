#!/usr/bin/env bash
# Plan, refuse anything a shared VPC must not see, then apply exactly that plan. Extra arguments go to terraform plan.
source "$(dirname "$0")/lib.sh"
terraform -chdir="$TF" init -input=false >"$WORK/tf-init.log"
terraform -chdir="$TF" plan -input=false -out=lab.tfplan "$@" >"$WORK/tf-plan.log"
terraform -chdir="$TF" show -json lab.tfplan | python3 "$ROOT/scripts/check_plan.py" ${ALLOW_UPDATE:+--allow-update}
[[ "${PLAN_ONLY:-}" ]] && exit 0
terraform -chdir="$TF" apply -input=false lab.tfplan | tee "$WORK/tf-apply.log" | grep -E 'Apply complete|Error'
