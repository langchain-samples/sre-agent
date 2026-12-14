"""Performance Analyzer subagent — CPU, memory, and latency analysis."""
from llm import get_subagent_model
from tools import (
    kubectl_top_pods,
    kubectl_top_nodes,
    kubectl_get_pods,
    kubectl_describe_deployment,
    kubectl_get_deployments,
    kubectl_get_hpa,
    kubectl_get_namespaces,
    kubectl_get_resource_quotas,
)

performance_analyzer_subagent = {
    "name": "performance-analyzer",
    "model": get_subagent_model(),
    "description": (
        "Analyze Kubernetes workload performance: CPU throttling, memory pressure, "
        "resource limits vs actual usage, OOM risk, and right-sizing recommendations. "
        "Returns actionable resource configuration changes."
    ),
    "system_prompt": (
        "Compare observed CPU and memory to requests/limits and distinguish an instantaneous observation from a trend. Check for missing metrics and explain uncertainty."
    ),
    "tools": [
        kubectl_get_namespaces,
        kubectl_get_deployments,
        kubectl_describe_deployment,
        kubectl_top_pods,
        kubectl_top_nodes,
        kubectl_get_pods,
        kubectl_get_hpa,
        kubectl_get_resource_quotas,
    ],
}
