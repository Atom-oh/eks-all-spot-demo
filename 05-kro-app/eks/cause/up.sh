#!/usr/bin/env bash
# On top of ../up.sh: the probe, and access logs of the load clients. Run from the root of the repository.
source scripts/lib.sh; lab_env; H=05-kro-app/eks/cause
kubectl get cm istio -n istio-system -o json | python3 -c '
import json, sys
o = json.load(sys.stdin); m = o["data"]["mesh"]
f = {"start": "START_TIME", "code": "RESPONSE_CODE", "flags": "RESPONSE_FLAGS", "why": "RESPONSE_CODE_DETAILS", "ms": "DURATION", "attempts": "UPSTREAM_REQUEST_ATTEMPT_COUNT", "to": "UPSTREAM_HOST",
     "transport": "UPSTREAM_TRANSPORT_FAILURE_REASON", "method": "REQ(:METHOD)", "path": "REQ(:PATH)", "service": "REQ(:AUTHORITY)", "zone": "RESP(X-ZONE)", "version": "RESP(X-VERSION)"}
if "name: failures" not in m:
    m = m.rstrip("\n") + "\nextensionProviders:\n- name: failures\n  envoyFileAccessLog:\n    path: /dev/stdout\n    logFormat:\n      labels:\n" + "".join(f"        {k}: \"%{v}%\"\n" for k, v in f.items())
print(json.dumps({"data": {"mesh": m}}))' >"$WORK/mesh-patch.json"
kubectl patch cm istio -n istio-system --type=merge --patch-file "$WORK/mesh-patch.json"
render $H/probe.yaml | kubectl apply -f -
kubectl rollout status deploy/probe-pods -n probe --timeout=120s
