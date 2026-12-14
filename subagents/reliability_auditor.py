"""Reliability Auditor subagent — PDBs, probes, endpoints, single-replica SPOFs."""
from llm import get_subagent_model
from tools import (
    kubectl_get_namespaces,
    kubectl_get_pdbs,
    kubectl_audit_probes,
    kubectl_get_endpoints,
    kubectl_audit_single_replicas,
    kubectl_get_deployments,
)

reliability_auditor_subagent = {
    "name": "reliability-auditor",
    "model": get_subagent_model(),
    "description": (
        "Audit Kubernetes reliability and resilience. Identifies workloads missing "
        "PodDisruptionBudgets (unprotected during node drains), containers without "
        "liveness/readiness probes, services with zero ready endpoints (traffic blackholes), "
        "and single-replica deployments (SPOFs). Returns a structured resilience report."
    ),
    "system_prompt": (
        "Check probes, endpoint readiness, single-replica dependencies and disruption budgets. Tie findings to a specific workload or service and identify the reliability impact."
    ),
    "tools": [
        kubectl_get_namespaces,
        kubectl_get_pdbs,
        kubectl_audit_probes,
        kubectl_get_endpoints,
        kubectl_audit_single_replicas,
        kubectl_get_deployments,
    ],
}
