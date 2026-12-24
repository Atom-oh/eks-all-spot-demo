#!/usr/bin/env bash
# 06-cost.sh sample | total [extra USD] | loop
source "$(dirname "$0")/lib.sh"; lab_env
[[ "$1" == loop ]] && {
  p="$(cat "$WORK/cost.pid" 2>/dev/null || true)"; [[ -n "$p" && "$(ps -o args= -p "$p" 2>/dev/null)" == *"06-cost.sh loop"* ]] && { log "already running as process $p"; exit 1; }
  echo $$ >"$WORK/cost.pid"; while :; do python3 "$ROOT/scripts/06-cost.py" sample 2>>"$WORK/cost.err" || true; sleep 300; done; }
python3 "$ROOT/scripts/06-cost.py" "$@"
