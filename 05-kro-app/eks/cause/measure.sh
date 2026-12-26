#!/usr/bin/env bash
# measure.sh ARM NUMBER | all | dry: eks/cause/reclaim.py with the lab environment. Run from the root of the repository.
source scripts/lib.sh; lab_env; exec python3 05-kro-app/eks/cause/reclaim.py "$@"
