#!/usr/bin/env bash
# measure.sh CASE NUMBER | all: eks/run.py with the lab environment. Run from the root of the repository.
source scripts/lib.sh; lab_env; exec python3 05-kro-app/eks/run.py "$@"
