#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "${BASH_SOURCE[0]}")/.."
export E2E_KUBE_CONTEXT=kind-sre-e2e
exec "${PYTHON:-python}" -m pytest -q tests/e2e/test_kind_detection.py --record-snapshots "$@"
