"""Resolution-memory lookup tool — lets the agent check for a known-working fix."""
from __future__ import annotations
from types import SimpleNamespace

from langchain.tools import tool

from memory_store import runbook_path, runbook_update_prompt
from monitor_state import fingerprint


def make_resolution_memory_tool(db):
    """
    Factory: bind a persistence handle to a LangChain tool.
    Call this once at startup, same pattern as make_slack_notification_tool.
    """

    @tool
    def check_resolution_memory(
        namespace: str,
        kind: str,
        resource_name: str,
        reason: str,
    ) -> str:
        """
        Check whether this exact finding pattern has a previously-approved fix
        on record, before proposing a new one.

        namespace: Kubernetes namespace (empty string for cluster-scoped resources)
        kind: resource kind, e.g. 'Deployment', 'Pod', 'HorizontalPodAutoscaler', 'Node'
        resource_name: the resource's name (raw pod names are fine — normalized internally)
        reason: the short failure reason, e.g. 'CrashLoopBackOff', 'OOMKilled'

        Use this before delegating a fix to change-executor. A result does not
        mean the fix will be auto-applied — HITL approval is still required
        every time — but it tells you (and the human approving it) whether this
        exact pattern has been solved before, and how many times it has worked.
        """
        fp = fingerprint(
            SimpleNamespace(namespace=namespace, kind=kind, resource_name=resource_name, reason=reason)
        )
        fixes = db.find_known_fixes(fp)
        path = runbook_path(fp)
        prior = f" Check `{path}` if it exists for reusable checks." if path else ""
        if not fixes:
            return "No known fix on record for this exact finding." + prior

        best = next((row for row in fixes if row.get("verified") or row.get("times_verified")), fixes[0])
        times = best.get("times_confirmed", 1)
        name = best.get("tool_name") or "unknown"
        verified = best.get("times_verified") or int(bool(best.get("verified")))
        evidence = (f"independently verified {verified}x" if verified else
                    "historically correlated with resolution, not independently verified")
        # Tool args can include config values or raw manifests; avoid replaying
        # them into agent prompts. The current target state must be read anyway.
        result = f"Known fix on record ({evidence}; correlated {times}x): {name}." + prior
        if verified:
            update = runbook_update_prompt(fp, name, best.get("tool_args") or {})
            if update:
                result += "\n" + update
        return result

    return check_resolution_memory
