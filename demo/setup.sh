#!/usr/bin/env bash
# Create a kind cluster with the demo workloads and a kubeconfig that uses the
# bot's real, restricted RBAC: the enumerated reader plus a writer role for
# demo-shop only.
set -euo pipefail
cd "$(dirname "$0")/.."
CLUSTER=${DEMO_CLUSTER:-sre-demo}
ADMIN="kind-$CLUSTER"
OUT=.demo
mkdir -p "$OUT"

missing=()
for tool in docker kind kubectl; do command -v "$tool" >/dev/null || missing+=("$tool"); done
if [ ${#missing[@]} -gt 0 ]; then
  echo "Missing: ${missing[*]}. On macOS: brew install kind kubectl, and install Docker Desktop." >&2
  exit 1
fi
docker info >/dev/null 2>&1 || { echo "Docker is not running. Start Docker Desktop and try again." >&2; exit 1; }
"${PYTHON:-python}" -c "import yaml" 2>/dev/null || { echo "Python dependencies are missing. Run: pip install -r requirements.txt" >&2; exit 1; }

kind get clusters | grep -qx "$CLUSTER" || kind create cluster --name "$CLUSTER" --wait 120s
k() { kubectl --context "$ADMIN" "$@"; }

k apply -f demo/manifests.yaml
k apply -f k8s/namespace.yaml -f k8s/serviceaccount.yaml -f k8s/clusterrole.yaml -f k8s/clusterrolebinding.yaml
WRITE_NAMESPACES=demo-shop "${PYTHON:-python}" k8s/render-writer-rbac.py | k apply -f -
k -n demo-shop rollout status deploy/web --timeout=120s

TOKEN=$(k -n sre-agent create token sre-agent --duration=2h)
SERVER=$(kubectl config view --raw --minify --context "$ADMIN" -o jsonpath='{.clusters[0].cluster.server}')
CA=$(kubectl config view --raw --minify --context "$ADMIN" -o jsonpath='{.clusters[0].cluster.certificate-authority-data}')
umask 077
cat > "$OUT/kubeconfig" <<KCFG
apiVersion: v1
kind: Config
clusters: [{name: demo, cluster: {server: "$SERVER", certificate-authority-data: "$CA"}}]
users: [{name: sre-agent, user: {token: "$TOKEN"}}]
contexts: [{name: sre-agent, context: {cluster: demo, user: sre-agent, namespace: demo-shop}}]
current-context: sre-agent
KCFG

echo "Waiting for checkout to start crashing..."
for _ in $(seq 60); do
  k -n demo-shop get pods -l app=checkout -o jsonpath='{.items[*].status.containerStatuses[*].restartCount}' | grep -qv '^0*$' && break
  sleep 2
done
echo
echo "The bot's identity can:"
for c in "list pods -A" "get secrets -n demo-shop" "patch deployments/scale -n demo-shop" "patch deployments/scale -n kube-system"; do
  printf "  %-42s %s\n" "$c" "$(k auth can-i $c --as=system:serviceaccount:sre-agent:sre-agent || true)"
done
echo
echo "Ready. Run: make demo-run"
