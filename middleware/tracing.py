"""Small, credential-optional LangSmith tracing and HITL feedback helpers."""
from __future__ import annotations

import logging
import os
from typing import Literal

from langsmith import Client, tracing_context
from langsmith.utils import get_env_var

log = logging.getLogger("sre-agent.tracing")
Trigger = Literal["scheduled", "mention", "api", "alert"]


def _labels(trigger: Trigger, namespace=None, fingerprint=None):
    values = {"trigger": trigger, "cluster": os.getenv("CLUSTER_NAME", "").strip() or "default"}
    if namespace is not None:
        values["namespace"] = namespace
    if fingerprint is not None:
        values["fingerprint"] = fingerprint
    return values, [f"trigger:{trigger}", f"cluster:{values['cluster']}"]


def trace_config(config: dict, *, trigger: Trigger, namespace=None, fingerprint=None) -> dict:
    """Return an invoke config with safe routing labels (no prompt text)."""
    labels, tags = _labels(trigger, namespace, fingerprint)
    existing_tags = [tag for tag in config.get("tags", []) if not tag.startswith(("trigger:", "cluster:"))]
    return {**config, "metadata": {**config.get("metadata", {}), **labels},
            "tags": [*existing_tags, *tags]}


def trace_scope(trigger: Trigger, *, namespace=None, fingerprint=None):
    """Label plain SDK calls, such as the bounded scheduled health check."""
    metadata, tags = _labels(trigger, namespace, fingerprint)
    return tracing_context(metadata=metadata, tags=tags)


def record_hitl_feedback(run_id, decision: str, actor: str) -> None:
    """Best-effort feedback. A tracing outage must not affect approval execution."""
    if not run_id or decision not in {"approve", "reject"} or not get_env_var("API_KEY"):
        return
    try:
        Client(timeout_ms=1500).create_feedback(
            run_id, key="hitl_decision", score=int(decision == "approve"), value=decision,
            source_info={"actor": actor},
        )
    except Exception:
        log.warning("Could not record HITL decision feedback", exc_info=True)
