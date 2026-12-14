"""Earned-autonomy suggestions; they never skip human approval."""
from __future__ import annotations

import hashlib
import json
import os


LOW_RISK = {"kubectl_scale_deployment", "kubectl_rollout_restart"}


def mode() -> str:
    value = os.getenv("AUTONOMY_MODE", "off").lower()
    if value not in {"off", "suggest"}:
        # Unattended remediation is intentionally unsupported: every material
        # change needs an explicit human approval.
        raise ValueError("AUTONOMY_MODE must be off or suggest")
    return value


def minimum_confirmations() -> int:
    value = int(os.getenv("AUTONOMY_MIN_CONFIRMATIONS", "3"))
    if value < 1:
        raise ValueError("AUTONOMY_MIN_CONFIRMATIONS must be positive")
    return value


def signature(tool: str, args: dict) -> str:
    return hashlib.sha256(json.dumps([tool, args], sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def eligible(db, verdict, tool: str, args: dict, finding: dict | None, changes: list) -> bool:
    if (mode() == "off" or not db or not db.available or not verdict.auto or tool not in LOW_RISK
            or not finding or len(changes) != 1):
        return False
    change = changes[0]
    if not change["rollback"].get("tool") or change["target"][1] not in {"deployment", "deployment_scale"}:
        return False
    if tool == "kubectl_scale_deployment" and not change["replicas_delta"]:
        return False
    return db.autonomy_confirmations(finding["fingerprint"], signature(tool, args)) >= minimum_confirmations()
