#!/usr/bin/env bash
# Check a built image: tests/container-smoke.sh IMAGE [KUBECONFIG]
# With the kubeconfig of a disposable cluster on this Linux host, it also reads that cluster.
set -euo pipefail
image=${1:?Give the image to check}
kubeconfig=${2:-}
data=$(mktemp -d)
name=gpupeek-smoke-$$
trap 'docker rm -f "$name" >/dev/null 2>&1 || true; rm -rf "$data"' EXIT
me=(--user "$(id -u):$(id -g)")

echo "One demo reading as the default user"
docker run --rm --read-only "$image" --demo --once |
  python3 -c 'import json, sys; assert json.load(sys.stdin)["nodes"]'

echo "kubectl runs"
docker run --rm --entrypoint kubectl "$image" version --client

echo "Dashboard and history with a published port, continuing a database from outside"
gpupeek() { PYTHONPATH="$(dirname "$0")/.." python3 -m gpupeek "$@"; }
gpupeek --demo --once --history "$data/elsewhere.sqlite" >/dev/null
mv "$data/elsewhere.sqlite" "$data/usage.sqlite"
sleep 1 # Readings are stored by the second.
docker run -d --name "$name" "${me[@]}" -v "$data:/data" -p 127.0.0.1::8794 \
  "$image" --demo --history usage.sqlite >/dev/null
url=http://$(docker port "$name" 8794/tcp)
page=$(curl -fsS --retry 20 --retry-delay 1 --retry-all-errors "$url/")
grep -q '<title>GPUpeek' <<<"$page"
curl -fsS "$url/status" | python3 -c 'import json, sys; assert json.load(sys.stdin)["nodes"]'
curl -fsS "$url/history?minutes=15" |
  python3 -c 'import json, sys; assert len(json.load(sys.stdin)["series"]) >= 2'

echo "Other host names are refused"
test "$(curl -s -o /dev/null -w '%{http_code}' -H 'Host: example.com' "$url/")" = 403

echo "Stops cleanly"
docker stop -t 10 "$name" >/dev/null
test "$(docker inspect -f '{{.State.ExitCode}}' "$name")" = 0

echo "The database works outside again"
mv "$data/usage.sqlite" "$data/back.sqlite"
gpupeek --report "$data/back.sqlite" >/dev/null
rows='import sqlite3, sys; print(sqlite3.connect(sys.argv[1]).execute("SELECT count(*) FROM samples").fetchone()[0])'
before=$(python3 -c "$rows" "$data/back.sqlite")
sleep 1
gpupeek --demo --once --history "$data/back.sqlite" >/dev/null
test "$before" -ge 2 && test "$(python3 -c "$rows" "$data/back.sqlite")" -gt "$before"

if [ -n "$kubeconfig" ]; then
  echo "Reads a cluster through a private kubeconfig"
  docker run --rm "${me[@]}" --network host -v "$kubeconfig:/kube/config:ro" \
    "$image" --listen 127.0.0.1 --once |
    python3 -c 'import json, sys; d = json.load(sys.stdin); print(d); assert d["cluster"] and "nodes" in d'
fi
echo "Image is good"
