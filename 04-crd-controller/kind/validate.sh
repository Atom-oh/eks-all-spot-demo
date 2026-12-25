#!/usr/bin/env bash
# What the API server refuses before any controller sees it. Dry run: nothing is stored.
cd "$(dirname "$0")"; export KUBECONFIG="$PWD/.work/kubeconfig"
try() {   # try TITLE SED-EXPRESSION
  echo "## $1"; sed -E -e "$2" -e 's/^metadata:.*/metadata: {name: try, namespace: fare}/' ../config/policy.yaml | kubectl create --dry-run=server -f - 2>&1; echo; }
try "as it is" ''
try "a request of 110 seconds does not fit into the notice" 's/longestRequestSeconds: 50/longestRequestSeconds: 110/'
try "an unknown capacity type" 's/\[on-demand\]/[reserved]/'
try "no workload" 's/^  workloads:/  workloads: []/; /deployment:/d'
try "a number written as text" 's/preStopSeconds: 10/preStopSeconds: ten/'
