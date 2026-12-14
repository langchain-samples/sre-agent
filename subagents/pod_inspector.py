"""Pod Inspector subagent — analyzes pod health, restarts, and failures."""
from llm import get_subagent_model
from tools import (
    kubectl_get_pods,
    kubectl_describe_pod,
    kubectl_get_pod_logs,
    kubectl_get_events,
    kubectl_get_namespaces,
)

pod_inspector_subagent = {
    "name": "pod-inspector",
    "model": get_subagent_model(),
    "description": (
        "Inspect pod health across namespaces. Identifies CrashLoopBackOff, "
        "OOMKilled, Pending, Evicted, and ImagePullBackOff issues. Fetches logs "
        "and events to diagnose root causes. Returns a structured health report "
        "with findings and recommended actions."
    ),
    "system_prompt": (
        "Inspect unhealthy pods, warning events and previous container logs. Load the matching symptom skill. Be specific about the namespace, container, exit reason and evidence."
    ),
    "tools": [
        kubectl_get_namespaces,
        kubectl_get_pods,
        kubectl_describe_pod,
        kubectl_get_pod_logs,
        kubectl_get_events,
    ],
}
