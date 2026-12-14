"""Policy-as-code. Unknown operations, namespaces and invalid rules fail closed."""
from __future__ import annotations

import json
import os
import re
from collections import Counter
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

import yaml
from pydantic import BaseModel, ConfigDict, Field, model_validator
from typing import Literal


class StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class Freeze(StrictModel):
    start: str
    end: str
    namespaces: list[str] = Field(default_factory=list)

    @model_validator(mode="after")
    def validate_range(self):
        if self.parse(self.start) >= self.parse(self.end):
            raise ValueError("freeze start must precede end")
        return self

    @staticmethod
    def parse(value: str) -> datetime:
        dt = datetime.fromisoformat(value)
        if dt.tzinfo is None:
            raise ValueError("freeze timestamps must include a UTC offset")
        return dt


Tier = Literal["prod", "staging", "dev", "protected"]


class Rule(StrictModel):
    enabled: bool = True
    tiers: list[Tier] = Field(default_factory=lambda: ["prod", "staging", "dev"])
    approvals: int = Field(default=1, ge=1, le=10)


class Policy(StrictModel):
    namespaces: dict[str, Tier] = Field(default_factory=dict)
    protected: list[str] = Field(default_factory=list)
    approvals: dict[Tier, int] = Field(default_factory=dict)
    auto_tiers: list[Literal["dev", "staging"]] = Field(default_factory=list)
    freezes: list[Freeze] = Field(default_factory=list)
    max_replicas_delta: int = Field(default=2, ge=0)
    max_bulk_targets: int = Field(default=5, ge=1, le=20)
    max_deployment_pods_deleted_percent: int = Field(default=25, ge=0, le=100)
    tools: dict[str, Rule] = Field(default_factory=dict)

    @model_validator(mode="after")
    def validate_rules(self):
        if set(self.tools) - WRITE_TOOLS:
            raise ValueError("tools policy contains unknown tool names")
        if any(not 1 <= n <= 10 for n in self.approvals.values()) or self.approvals.get("prod", 2) < 2:
            raise ValueError("approvals must be 1–10 and production requires at least two")
        return self


WRITE_TOOLS = frozenset({f"kubectl_{name}" for name in (
    "scale_deployment", "scale_bulk", "patch_resource_limits", "patch_hpa", "delete_pod",
    "resize_pvc", "apply_manifest", "cordon_node", "uncordon_node", "rollout_restart",
    "rollback_deployment", "delete_resources_bulk", "patch_configmap", "delete_resource",
    "apply_custom_resource", "delete_custom_resource", "restore_restart_annotation",
)} | {"helm_upgrade_release", "helm_rollback_release", "helm_add_repo"})


# Generic apply is intentionally limited to these namespaced kinds and off unless
# explicitly opted in. Arbitrary CRDs and Helm charts can have cluster-wide effects.
_APPLY_KINDS = {"Deployment", "StatefulSet", "DaemonSet", "Service", "ConfigMap", "Ingress", "HorizontalPodAutoscaler"}
_NODE_TOOLS = {"kubectl_cordon_node", "kubectl_uncordon_node"}
_DEFAULT_DENY = {"kubectl_apply_manifest", "kubectl_patch_configmap", "kubectl_delete_resource", "kubectl_delete_resources_bulk"} | _NODE_TOOLS
_SUPPORTED = WRITE_TOOLS - {"helm_upgrade_release", "helm_rollback_release", "helm_add_repo", "kubectl_apply_custom_resource", "kubectl_delete_custom_resource"}


@dataclass(frozen=True)
class Verdict:
    tiers: tuple[str, ...]
    approvals: int
    auto: bool


class PolicyDenied(ValueError):
    pass


def load_policy() -> Policy:
    path = os.getenv("POLICY_PATH")
    if not path:
        return Policy()
    return Policy.model_validate(yaml.safe_load(Path(path).read_text()))


def _targets(tool: str, args: dict) -> list[str]:
    if tool in _NODE_TOOLS:
        return ["<cluster>"]
    if tool in {"kubectl_scale_bulk", "kubectl_delete_resources_bulk"}:
        targets = json.loads(args["targets_json"])
        if not isinstance(targets, list) or not targets or any(not isinstance(t, dict) for t in targets):
            raise PolicyDenied("bulk targets must be a nonempty array of objects")
        for t in targets:
            if tool == "kubectl_scale_bulk":
                if t.get("kind", "deployment").lower() not in {"deployment", "statefulset"}:
                    raise PolicyDenied("scale supports only deployments and statefulsets")
                if type(t.get("replicas")) is not int or t["replicas"] < 1:
                    raise PolicyDenied("scaling to zero or a non-integer is not supported")
            elif t.get("resource_type", "").lower() != "pod":
                raise PolicyDenied("bulk delete is restricted to controller-managed pods")
        return [t.get("namespace", "default") for t in targets]
    if tool == "kubectl_apply_manifest":
        doc = yaml.safe_load(args["manifest_yaml"])
        if not isinstance(doc, dict) or doc.get("kind") not in _APPLY_KINDS:
            raise PolicyDenied("unsupported manifest kind")
        if not doc.get("metadata", {}).get("name"):
            raise PolicyDenied("manifest must name one resource")
        return [doc["metadata"].get("namespace", "default")]
    if tool == "kubectl_scale_deployment" and (type(args.get("replicas")) is not int or args["replicas"] < 1):
        raise PolicyDenied("scaling to zero or a non-integer is not supported")
    if tool == "kubectl_delete_pod" and args.get("force"):
        raise PolicyDenied("force deletion is not permitted")
    return [args.get("namespace", "default")]


def evaluate(policy: Policy, tool: str, args: dict, changes=(), *, now=None) -> Verdict:
    if tool not in _SUPPORTED:
        raise PolicyDenied("tool has no supported safety policy")
    rule = policy.tools.get(tool, Rule(enabled=tool not in _DEFAULT_DENY))
    if not rule.enabled:
        raise PolicyDenied("tool is disabled by policy")
    namespaces = _targets(tool, args)
    if len(namespaces) > policy.max_bulk_targets:
        raise PolicyDenied(f"bulk target count exceeds {policy.max_bulk_targets}")
    allowed = {ns.strip() for ns in os.getenv("WRITE_NAMESPACES", "").split(",") if ns.strip()}
    protected = set(policy.protected) | {n.strip() for n in os.getenv("PROTECTED_NAMESPACES", "").split(",")}
    tiers = set()
    now = now or datetime.now(timezone.utc)
    for namespace in namespaces:
        if tool in _NODE_TOOLS and namespace == "<cluster>":
            if os.getenv("ALLOW_NODE_CORDON", "").lower() != "true":
                raise PolicyDenied("node changes require ALLOW_NODE_CORDON=true")
            tier = "prod"
        else:
            if not isinstance(namespace, str) or not re.fullmatch(r"[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?", namespace):
                raise PolicyDenied("invalid namespace")
            if namespace.startswith("kube-") or namespace == "sre-agent" or namespace in protected:
                raise PolicyDenied(f"namespace {namespace} is protected")
            if namespace not in allowed:
                raise PolicyDenied(f"namespace {namespace} is not in WRITE_NAMESPACES")
            # Unclassified targets are treated as production, never development.
            tier = policy.namespaces.get(namespace, "prod")
        if tier == "protected" or tier not in rule.tiers:
            raise PolicyDenied(f"tool is disallowed in tier {tier}")
        if any(w.parse(w.start) <= now < w.parse(w.end) and (not w.namespaces or namespace in w.namespaces) for w in policy.freezes):
            raise PolicyDenied(f"change freeze applies to {namespace}")
        tiers.add(tier)
    _check_blast_radius(policy, changes)
    approvals = max(rule.approvals, *(policy.approvals.get(tier, 2 if tier == "prod" else 1) for tier in tiers))
    return Verdict(tuple(sorted(tiers)), approvals, approvals == 1 and tiers <= set(policy.auto_tiers))


def _check_blast_radius(policy: Policy, changes) -> None:
    pod_counts = Counter()
    replica_limits = {}
    targets = set()
    for change in changes:
        key = tuple(change["target"])
        if key in targets:
            raise PolicyDenied("duplicate targets are not allowed")
        targets.add(key)
        if change.get("scales_to_zero"):
            raise PolicyDenied("scaling to zero is not supported")
        if change.get("replicas_delta", 0) > policy.max_replicas_delta:
            raise PolicyDenied(f"replica delta exceeds {policy.max_replicas_delta}")
        if change.get("deleted_pod"):
            owner = change.get("deployment_owner")
            if not owner:
                raise PolicyDenied("only deployment-managed pods with verified ownership may be deleted")
            uid, replicas = owner
            pod_counts[uid] += 1
            replica_limits[uid] = min(replicas, replica_limits.get(uid, replicas))
    for uid, count in pod_counts.items():
        if count * 100 > replica_limits[uid] * policy.max_deployment_pods_deleted_percent:
            raise PolicyDenied("deletion exceeds deployment pod blast-radius limit")
