#!/usr/bin/env bash
# image.sh DIR BINARY TAG: build one of the three Go programs into a scratch image. For the application of part 1 a fault is
# added that part 1 did not need: a version with "late" in its name answers well as a canary and fails once it runs in a zone.
# The load client can open a connection for every request: kind has no mesh that would choose a Pod for every request.
set -euo pipefail
src="$(realpath "$1")"; d="$(mktemp -d)"; trap 'rm -r "$d"' EXIT
CA="${CA_BUNDLE:-/etc/ssl/certs/ca-certificates.crt}"; cp "$CA" "$d/ca-certificates.crt"
over=()
if [[ "$2" == app ]]; then
  sed 's/if strings.Contains(version, "bad") \&\&/if (strings.Contains(version, "bad") || strings.Contains(version, "late") \&\& os.Getenv("TIER") == "main") \&\&/' "$src/web.go" >"$d/web.go"
  cmp -s "$src/web.go" "$d/web.go" && { echo "web.go has changed, the fault was not added" >&2; exit 1; }
  # and the requests in flight at this moment, next to the average over 3 s that KEDA reads (eks/cause)
  sed -i 's/^\t\tfmt.Fprintf(w, "# TYPE %\[1\]s_inflight gauge/\t\tfmt.Fprintf(w, "# TYPE %[1]s_inflight_now gauge\\n%[1]s_inflight_now %[2]d\\n", metric, inflight.Load())\n&/' "$d/web.go"
  grep -q inflight_now "$d/web.go" || { echo "web.go has changed, inflight_now was not added" >&2; exit 1; }
  sed 's/&http.Transport{/\&http.Transport{DisableKeepAlives: os.Getenv("NEW_CONNECTIONS") != "", /; s/^\t"net\/http"$/&\n\t"os"/' "$src/load.go" >"$d/load.go"
  cmp -s "$src/load.go" "$d/load.go" && { echo "load.go has changed" >&2; exit 1; }
  printf '{"Replace":{"%s":"%s","%s":"%s"}}' "$src/web.go" "$d/web.go" "$src/load.go" "$d/load.go" >"$d/overlay.json"; over=(-overlay "$d/overlay.json")
fi
( cd "$src" && CGO_ENABLED=0 GOOS=linux go build -trimpath -ldflags='-s -w' "${over[@]}" -o "$d/$2" . )
printf 'FROM scratch\nCOPY --chmod=0755 %s /app\nCOPY --chmod=0644 ca-certificates.crt /etc/ssl/certs/ca-certificates.crt\nUSER 65532\nENTRYPOINT ["/app"]\n' "$2" >"$d/Dockerfile"
docker build -q -t "$3" "$d"
