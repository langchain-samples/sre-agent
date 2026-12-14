"""Job Inspector subagent — analyzes Kubernetes Jobs and CronJobs."""
from llm import get_subagent_model
from tools import (
    kubectl_get_namespaces,
    kubectl_get_jobs,
    kubectl_get_cronjobs,
    kubectl_get_pod_logs,
    kubectl_get_events,
)

job_inspector_subagent = {
    "name": "job-inspector",
    "model": get_subagent_model(),
    "description": (
        "Inspect Kubernetes Jobs and CronJobs. Identifies failed jobs, suspended CronJobs, "
        "jobs stuck in active state, and CronJobs that haven't run successfully recently. "
        "Fetches logs and events for failed jobs to diagnose root causes."
    ),
    "system_prompt": (
        "Use the failed-cronjob skill to inspect jobs and schedules. Distinguish recent failed runs, intentional suspension and missed execution."
    ),
    "tools": [
        kubectl_get_namespaces,
        kubectl_get_jobs,
        kubectl_get_cronjobs,
        kubectl_get_pod_logs,
        kubectl_get_events,
    ],
}
