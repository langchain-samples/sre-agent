"""Scaling Analyzer subagent — evaluates HPA config, replica counts, and sizing."""
from llm import get_subagent_model
from tools import (
    kubectl_get_deployments,
    kubectl_describe_deployment,
    kubectl_get_hpa,
    kubectl_top_pods,
    kubectl_top_nodes,
    kubectl_get_namespaces,
    kubectl_get_resource_quotas,
)

scaling_analyzer_subagent = {
    "name": "scaling-analyzer",
    "model": get_subagent_model(),
    "description": (
        "Analyze horizontal pod autoscaling, replica counts, and workload sizing. "
        "Identifies under-scaled, over-scaled, or misconfigured HPAs. Checks node "
        "capacity vs workload demand. Returns sizing recommendations."
    ),
    "system_prompt": (
        "Check HPA current/desired/max, replicas, quotas and available node capacity. Separate planned scaling from saturation. Do not extrapolate from missing metrics."
    ),
    "tools": [
        kubectl_get_namespaces,
        kubectl_get_deployments,
        kubectl_describe_deployment,
        kubectl_get_hpa,
        kubectl_top_pods,
        kubectl_top_nodes,
        kubectl_get_resource_quotas,
    ],
}
