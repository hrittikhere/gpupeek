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

echo "Dashboard and history with a published port"
docker run -d --name "$name" "${me[@]}" -v "$data:/data" -p 127.0.0.1::8794 \
  "$image" --demo --history usage.sqlite >/dev/null
url=http://$(docker port "$name" 8794/tcp)
page=$(curl -fsS --retry 20 --retry-delay 1 --retry-all-errors "$url/")
grep -q '<title>GPUpeek' <<<"$page"
curl -fsS "$url/status" | python3 -c 'import json, sys; assert json.load(sys.stdin)["nodes"]'
test -s "$data/usage.sqlite"

echo "Other host names are refused"
test "$(curl -s -o /dev/null -w '%{http_code}' -H 'Host: example.com' "$url/")" = 403

echo "Stops cleanly"
docker stop -t 10 "$name" >/dev/null
test "$(docker inspect -f '{{.State.ExitCode}}' "$name")" = 0

if [ -n "$kubeconfig" ]; then
  echo "Reads a cluster through a private kubeconfig"
  docker run --rm "${me[@]}" --network host -v "$kubeconfig:/kube/config:ro" \
    "$image" --listen 127.0.0.1 --once |
    python3 -c 'import json, sys; d = json.load(sys.stdin); print(d); assert d["cluster"] and "nodes" in d'
fi
echo "Image is good"
