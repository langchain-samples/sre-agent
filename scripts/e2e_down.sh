#!/usr/bin/env bash
set -euo pipefail
nodes=$(kind get nodes --name sre-e2e)
if [[ -z "$nodes" ]]; then
  exit 0
fi
namespaces=$(kubectl --context kind-sre-e2e get namespaces -o name)
if grep -q '^namespace/wt-' <<< "$namespaces"; then
  printf '%s\n' 'Refusing to delete the shared kind cluster while wt-* namespaces exist.' >&2
  exit 1
fi
kind delete cluster --name sre-e2e
