"""Security Auditor subagent — RBAC, pod security, network policies, image hygiene."""
from llm import get_subagent_model
from tools import (
    kubectl_get_namespaces,
    kubectl_get_rbac_summary,
    kubectl_audit_pod_security,
    kubectl_get_network_policies,
    kubectl_audit_image_tags,
)

security_auditor_subagent = {
    "name": "security-auditor",
    "model": get_subagent_model(),
    "description": (
        "Audit Kubernetes security posture. Checks RBAC for overly broad permissions and "
        "cluster-admin bindings, scans pods for privileged containers / hostNetwork / root "
        "execution, identifies namespaces with no NetworkPolicies, and flags :latest image "
        "tags or non-standard registries. Returns a structured security findings report."
    ),
    "system_prompt": (
        "Check pod security, access scope, network policy and image tagging. Never access or expose secrets. Ground findings in observed configuration and distinguish exposure from confirmed impact."
    ),
    "tools": [
        kubectl_get_namespaces,
        kubectl_get_rbac_summary,
        kubectl_audit_pod_security,
        kubectl_get_network_policies,
        kubectl_audit_image_tags,
    ],
}
