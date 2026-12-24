#!/usr/bin/env bash
# 06-cost.sh sample | total [extra USD] | loop
source "$(dirname "$0")/lib.sh"; lab_env
[[ "$1" == loop ]] && { echo $$ >"$WORK/cost.pid"; while :; do python3 "$ROOT/scripts/06-cost.py" sample 2>>"$WORK/cost.err" || true; sleep 300; done; }
python3 "$ROOT/scripts/06-cost.py" "$@"
