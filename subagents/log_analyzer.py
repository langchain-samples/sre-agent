"""Log Analyzer subagent — detects errors and anomalies in pod logs."""
from llm import get_subagent_model
from tools import (
    kubectl_get_pods,
    kubectl_get_pod_logs,
    kubectl_get_events,
    kubectl_get_namespaces,
    kubectl_describe_pod,
)

log_analyzer_subagent = {
    "name": "log-analyzer",
    "model": get_subagent_model(),
    "description": (
        "Analyze pod logs across namespaces to detect errors, exceptions, panics, "
        "OOM kills, connection failures, and other anomalies. Identifies error "
        "patterns and surfaces the most critical issues with context."
    ),
    "system_prompt": (
        "Scope the namespace and recent logs; read the previous container for crashes. Use small excerpts (at most five lines), report actionable patterns and corroborate them with events."
    ),
    "tools": [
        kubectl_get_namespaces,
        kubectl_get_pods,
        kubectl_get_pod_logs,
        kubectl_get_events,
        kubectl_describe_pod,
    ],
}
