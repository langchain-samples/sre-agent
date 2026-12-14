#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")/.."
kind delete cluster --name "${DEMO_CLUSTER:-sre-demo}"
rm -rf .demo
