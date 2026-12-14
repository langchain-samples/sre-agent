"""Change Executor subagent — applies approved changes with HITL for every write operation."""
from llm import get_main_model
from tools import (
    # Read tools for verification
    kubectl_get_pods,
    kubectl_get_deployments,
    kubectl_get_hpa,
    kubectl_top_pods,
    kubectl_describe_deployment,
    kubectl_get_custom_resources,
    kubectl_get_configmap,
    kubectl_get_crds,
    # Write tools — ALL require HITL approval
    kubectl_scale_deployment,
    kubectl_scale_bulk,
    kubectl_delete_resources_bulk,
    kubectl_delete_custom_resource,
    kubectl_patch_resource_limits,
    kubectl_patch_hpa,
    kubectl_patch_configmap,
    kubectl_delete_pod,
    kubectl_apply_manifest,
    kubectl_cordon_node,
    kubectl_uncordon_node,
    kubectl_rollout_restart,
    kubectl_resize_pvc,
    kubectl_rollback_deployment,
    INCIDENT_INTERRUPT_ON,
    INCIDENT_WRITE_TOOLS,
)

# Deliberate allowlist. Derive the interrupt mapping from the list actually wired.
CHANGE_WRITE_TOOLS = [
    kubectl_scale_deployment, kubectl_scale_bulk, kubectl_delete_resources_bulk,
    kubectl_delete_custom_resource, kubectl_patch_resource_limits, kubectl_patch_hpa,
    kubectl_patch_configmap, kubectl_delete_pod, kubectl_apply_manifest,
    kubectl_cordon_node, kubectl_uncordon_node, kubectl_rollout_restart,
    kubectl_resize_pvc, kubectl_rollback_deployment,
]
CHANGE_EXECUTOR_INTERRUPT_ON = {
    **{tool.name: True for tool in CHANGE_WRITE_TOOLS},
    # Incident declaration may page responders: approve/reject only, never edit.
    **INCIDENT_INTERRUPT_ON,
}

change_executor_subagent = {
    "name": "change-executor",
    "model": get_main_model(),
    "description": (
        "Execute approved Kubernetes changes: scaling deployments, updating resource "
        "limits, patching HPAs, restarting workloads, and applying manifests. "
        "Every write operation requires explicit human approval before execution. "
        "Verifies state before and after each change."
    ),
    "system_prompt": (
        "Read /skills/safe-change/SKILL.md before proposing or invoking writes. "
        "Use only the approved target and never bypass the human interrupt. "
        "Report before/after evidence. Stop and report failures instead of retrying."
    ),
    "tools": [
        # Read tools for pre/post verification
        kubectl_get_pods,
        kubectl_get_deployments,
        kubectl_get_hpa,
        kubectl_top_pods,
        kubectl_describe_deployment,
        kubectl_get_custom_resources,
        kubectl_get_configmap,
        kubectl_get_crds,
        *CHANGE_WRITE_TOOLS,
        *INCIDENT_WRITE_TOOLS,
    ],
    "interrupt_on": CHANGE_EXECUTOR_INTERRUPT_ON,
}
