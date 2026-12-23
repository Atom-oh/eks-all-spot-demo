#!/usr/bin/env bash
# Runs bench/run.py with the lab environment. Example: 05-measure.sh zone --label A --zone a --rep 1
source "$(dirname "$0")/lib.sh"; lab_env; exec python3 "$ROOT/bench/run.py" "$@"
