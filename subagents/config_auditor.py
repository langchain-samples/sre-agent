"""Config Auditor subagent — resource limits, PV hygiene, selector mismatches, LimitRanges."""
from llm import get_subagent_model
from tools import (
    kubectl_get_namespaces,
    kubectl_audit_missing_limits,
    kubectl_get_pvs,
    kubectl_get_limit_ranges,
    kubectl_audit_selector_mismatch,
    kubectl_get_resource_quotas,
)

config_auditor_subagent = {
    "name": "config-auditor",
    "model": get_subagent_model(),
    "description": (
        "Audit Kubernetes configuration hygiene. Finds containers missing resource requests/limits "
        "(noisy neighbor risk), orphaned PersistentVolumes wasting storage, services with selector "
        "mismatches (silent traffic blackholes), and LimitRange/ResourceQuota configuration. "
        "Returns a structured hygiene report with remediation recommendations."
    ),
    "system_prompt": (
        "Inspect missing limits, orphaned persistent volumes, limit ranges and selector mismatches. Compare expected vs actual references. Load a storage or operator skill only when relevant."
    ),
    "tools": [
        kubectl_get_namespaces,
        kubectl_audit_missing_limits,
        kubectl_get_pvs,
        kubectl_get_limit_ranges,
        kubectl_audit_selector_mismatch,
        kubectl_get_resource_quotas,
    ],
}
