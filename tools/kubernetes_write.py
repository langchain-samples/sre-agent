"""Write Kubernetes tools — ALL require human approval via HITL before execution."""
from __future__ import annotations
import copy
import difflib
import hashlib
import json
import os
import traceback
from contextvars import ContextVar
from dataclasses import dataclass, field
import yaml
from langchain.tools import tool
from kubernetes.client.rest import ApiException
from kubernetes import client as k8s_client
from .k8s_client import core_v1, apps_v1, autoscaling_v2, networking_v1, custom_objects, apiextensions_v1


_REQUEST_TIMEOUT = (3, 8)
_RESTART_ANNOTATION = "kubectl.kubernetes.io/restartedAt"


@dataclass
class _MutationContext:
    dry_run: bool
    expected: list[dict] = field(default_factory=list)
    changes: list[dict] = field(default_factory=list)


_ACTIVE: ContextVar[_MutationContext | None] = ContextVar("k8s_mutation_context", default=None)


def _serialize(obj) -> dict:
    return k8s_client.ApiClient().sanitize_for_serialization(obj) if obj is not None else {}


def _json(data) -> str:
    return json.dumps(data, sort_keys=True, separators=(",", ":"))


def _intent(obj) -> dict:
    """Remove status/controller bookkeeping; compare substantive desired state."""
    data = copy.deepcopy(_serialize(obj))
    data.pop("status", None)
    meta = data.get("metadata", {})
    for key in ("managedFields", "resourceVersion", "creationTimestamp", "generation", "selfLink"):
        meta.pop(key, None)
    meta.get("annotations", {}).pop("deployment.kubernetes.io/revision", None)
    return data


def _presentation(data: dict) -> dict:
    """Show changed fields without publishing opaque payloads or credentials."""
    def redact(value):
        if isinstance(value, dict):
            return {k: ("<redacted>" if k in {
                "data", "binaryData", "stringData", "annotations", "env", "envFrom", "args", "command", "uid",
            } else redact(v)) for k, v in value.items()}
        if isinstance(value, list):
            return [redact(v) for v in value]
        return value
    return redact(data)


def _controller(obj, kind: str):
    return next((ref for ref in obj.metadata.owner_references or [] if ref.controller and ref.kind == kind), None)


def _pod_owner(obj, namespace: str):
    ref = _controller(obj, "ReplicaSet")
    if not ref:
        return None
    replica_set = apps_v1().read_namespaced_replica_set(ref.name, namespace, _request_timeout=_REQUEST_TIMEOUT)
    if replica_set.metadata.uid != ref.uid:
        return None
    ref = _controller(replica_set, "Deployment")
    if not ref:
        return None
    deploy = apps_v1().read_namespaced_deployment(ref.name, namespace, _request_timeout=_REQUEST_TIMEOUT)
    if deploy.metadata.uid != ref.uid:
        return None
    # Use the smaller of desired and available counts. A degraded rollout must
    # not lose more pods just because its desired replica count is large.
    return [ref.uid, min(deploy.spec.replicas or 0, deploy.status.available_replicas or 0)]


def _mutation_details(method, args):
    parts = method.__name__.split("_", 2)
    verb, scope = parts[:2]
    kind = parts[2] if len(parts) == 3 else scope
    if len(parts) == 2:
        scope = "cluster"
    if kind == "custom_object":
        raise ValueError("custom resources have no safe mutation plan")
    if scope == "namespaced":
        if verb == "create":
            namespace, body = args
            name = body["metadata"]["name"]
        else:
            name, namespace = args[:2]
        read_args = (name, namespace)
    else:
        namespace, name, read_args = "", args[0], (args[0],)
    reader = getattr(method.__self__, f"read_{scope}_{kind}" if scope == "namespaced" else f"read_{kind}")
    return verb, kind, namespace, name, reader, read_args


def _replica_delta(kind, before, after) -> int:
    if kind == "horizontal_pod_autoscaler":
        old, new = before.get("spec", {}), after.get("spec", {})
        return max((abs(new.get(k, 1) - old.get(k, 0)) for k in ("minReplicas", "maxReplicas")), default=0)
    if kind not in {"deployment", "deployment_scale", "stateful_set"}:
        return 0
    return abs(after.get("spec", {}).get("replicas", 0) - before.get("spec", {}).get("replicas", 0))


def _mutate(method, *args, **kwargs):
    active = _ACTIVE.get()
    if active is None:
        return method(*args, **kwargs)
    verb, kind, namespace, name, reader, read_args = _mutation_details(method, args)
    target = [verb, kind, namespace, name]
    try:
        obj = reader(*read_args, _request_timeout=_REQUEST_TIMEOUT)
    except ApiException as exc:
        if exc.status != 404:
            raise
        obj = None
    if verb == "create" and obj is not None:
        # Apply tries create then patch, but no speculative live create is sent.
        raise ApiException(status=409, reason="resource already exists")
    if verb != "create" and obj is None:
        raise ValueError("target no longer exists")
    before = _intent(obj)
    before_hash = hashlib.sha256(_json(before).encode()).hexdigest()
    pod_delete = verb == "delete" and kind == "pod"
    owner = _pod_owner(obj, namespace) if pod_delete else None
    if not active.dry_run:
        previous = active.expected[len(active.changes)]
        if previous["target"] != target or previous["before_hash"] != before_hash or previous.get("deployment_owner") != owner:
            raise ValueError("live target changed after preview; re-propose the action")
    if verb == "patch":
        body = copy.deepcopy(args[-1])
        body.setdefault("metadata", {})["resourceVersion"] = obj.metadata.resource_version
        args = (*args[:-1], body)
    elif verb == "delete":
        kwargs["body"] = copy.deepcopy(kwargs["body"])
        kwargs["body"].preconditions = k8s_client.V1Preconditions(
            uid=obj.metadata.uid, resource_version=obj.metadata.resource_version,
        )
    if active.dry_run:
        kwargs["dry_run"] = "All"
        if verb == "delete":
            # When DeleteOptions is present, the apiserver reads dryRun from
            # that body; a query parameter alone does not prevent deletion.
            kwargs["body"].dry_run = ["All"]
    result = method(*args, **kwargs, _request_timeout=_REQUEST_TIMEOUT)
    if not active.dry_run:
        previous["applied_hash"] = hashlib.sha256(_json(_intent(result)).encode()).hexdigest()
        active.changes.append(previous)
        return result
    after = {} if verb == "delete" else _intent(result)
    # A restart timestamp is recomputed during live execution. Preserve its
    # presence, but not the exact preview timestamp, in the approval signature.
    if verb == "patch":
        marker = args[-1].get("spec", {}).get("template", {}).get("metadata", {}).get("annotations", {})
        if _RESTART_ANNOTATION in marker and marker[_RESTART_ANNOTATION] is not None:
            annotations = after.get("spec", {}).get("template", {}).get("metadata", {}).get("annotations", {})
            if _RESTART_ANNOTATION in annotations:
                annotations[_RESTART_ANNOTATION] = "<execution time>"
    if verb == "create":
        after.get("metadata", {}).pop("uid", None)
    diff = "\n".join(difflib.unified_diff(
        json.dumps(_presentation(before), indent=2, sort_keys=True).splitlines(),
        json.dumps(_presentation(after), indent=2, sort_keys=True).splitlines(),
        fromfile="before", tofile="server dry-run", n=1,
    ))
    if not diff:
        diff = "No visible field changes (redacted fields or no-op)."
    active.changes.append({
        "target": target, "before_hash": before_hash,
        "after_hash": hashlib.sha256(_json(after).encode()).hexdigest(),
        "diff": diff if len(diff) <= 1400 else diff[:1400] + "\n[diff truncated]", "replicas_delta": _replica_delta(kind, before, after),
        "deleted_pod": pod_delete, "deployment_owner": owner,
        "scales_to_zero": (kind in {"deployment", "deployment_scale", "stateful_set"} and verb != "delete"
                           and after.get("spec", {}).get("replicas") == 0
                           and (kind == "deployment_scale" or before.get("spec", {}).get("replicas") != 0)),
        "rollback": _rollback(verb, kind, namespace, name, before, obj, args),
    })
    return result


def _rollback(verb, kind, ns, name, before, obj, args) -> dict:
    if verb == "create":
        return {"summary": "Review removal of the newly created resource; creation may have external effects."}
    if verb == "delete":
        return {"summary": "Delete cannot be undone; inspect its controller and restore from source control if needed."}
    if kind == "deployment_scale":
        replicas = before["spec"]["replicas"]
        return {"summary": f"Restore {name} to {replicas} replicas", "tool": "kubectl_scale_deployment",
                "args": {"deployment_name": name, "namespace": ns, "replicas": replicas}}
    if kind == "node":
        was_cordoned = before.get("spec", {}).get("unschedulable", False)
        return {"summary": f"Restore original cordon state ({was_cordoned})", "tool": (
                    "kubectl_cordon_node" if was_cordoned else "kubectl_uncordon_node"
                ), "args": {"node_name": name}}
    if kind == "deployment":
        annotations = ((before.get("spec", {}).get("template", {}).get("metadata", {})).get("annotations") or {})
        patch_annotations = args[-1].get("spec", {}).get("template", {}).get("metadata", {}).get("annotations", {})
        if _RESTART_ANNOTATION in patch_annotations:
            return {"summary": "Restore the previous restart annotation (triggers another rollout; cannot undo terminated pods)",
                    "tool": "kubectl_restore_restart_annotation", "args": {
                        "deployment_name": name, "namespace": ns, "annotation": annotations.get(_RESTART_ANNOTATION),
                    }}
        revision = (obj.metadata.annotations or {}).get("deployment.kubernetes.io/revision", "unknown")
        return {"summary": f"Review previous deployment revision {revision} and restore the desired template from source control."}
    if kind == "persistent_volume_claim":
        return {"summary": "PVC growth cannot be undone in place. Review backup and replacement volume."}
    return {"summary": "Restore previous configuration from source control after checking live state."}


def preview_write(tool, args: dict) -> list[dict]:
    """Invoke the same tool against apiserver dry-run; never fall back to live."""
    context = _MutationContext(dry_run=True)
    token = _ACTIVE.set(context)
    try:
        result = tool.invoke(args)
        if not mutation_succeeded(result) or not context.changes:
            raise ValueError("server dry-run failed or produced no mutation")
        return context.changes
    finally:
        _ACTIVE.reset(token)


def mutation_succeeded(result) -> bool:
    return isinstance(result, str) and not result.startswith(("ERROR", "REFUSED")) and "✗" not in result


def run_guarded(run, changes):
    context = _MutationContext(dry_run=False, expected=changes)
    token = _ACTIVE.set(context)
    try:
        result = run()
        return result, len(context.changes) == len(changes)
    finally:
        _ACTIVE.reset(token)


def _safe(fn):
    try:
        return fn()
    except ApiException as e:
        return f"ERROR [{e.status}]: {e.reason} — {e.body}"
    except Exception:
        return f"ERROR: {traceback.format_exc(limit=3)}"


@tool
def kubectl_scale_deployment(
    deployment_name: str,
    namespace: str,
    replicas: int,
) -> str:
    """
    Scale a deployment to the specified number of replicas.
    REQUIRES HUMAN APPROVAL before execution.
    """
    def _run():
        patch = {"spec": {"replicas": replicas}}
        _mutate(apps_v1().patch_namespaced_deployment_scale,
            deployment_name, namespace, patch
        )
        return f"Scaled {deployment_name} in {namespace} to {replicas} replicas."
    return _safe(_run)


@tool
def kubectl_patch_resource_limits(
    deployment_name: str,
    namespace: str,
    container_name: str,
    cpu_request: str = "",
    cpu_limit: str = "",
    memory_request: str = "",
    memory_limit: str = "",
) -> str:
    """
    Patch CPU and/or memory resource requests/limits for a container in a deployment.
    Provide values in Kubernetes format (e.g. cpu_limit='500m', memory_limit='512Mi').
    REQUIRES HUMAN APPROVAL before execution.
    """
    def _run():
        resources: dict = {"requests": {}, "limits": {}}
        if cpu_request:
            resources["requests"]["cpu"] = cpu_request
        if memory_request:
            resources["requests"]["memory"] = memory_request
        if cpu_limit:
            resources["limits"]["cpu"] = cpu_limit
        if memory_limit:
            resources["limits"]["memory"] = memory_limit
        resources = {k: v for k, v in resources.items() if v}
        if not resources:
            return "ERROR: at least one resource value must be provided"

        patch = {
            "spec": {
                "template": {
                    "spec": {
                        "containers": [
                            {"name": container_name, "resources": resources}
                        ]
                    }
                }
            }
        }
        _mutate(apps_v1().patch_namespaced_deployment, deployment_name, namespace, patch)
        return f"Patched resources on {container_name} in {deployment_name}/{namespace}: {resources}"
    return _safe(_run)


@tool
def kubectl_patch_hpa(
    hpa_name: str,
    namespace: str,
    min_replicas: int = 0,
    max_replicas: int = 0,
    target_cpu_utilization: int = 0,
) -> str:
    """
    Patch a HorizontalPodAutoscaler — update min/max replicas or target CPU %.
    Pass 0 to leave a value unchanged.
    REQUIRES HUMAN APPROVAL before execution.
    """
    def _run():
        patch: dict = {"spec": {}}
        if min_replicas > 0:
            patch["spec"]["minReplicas"] = min_replicas
        if max_replicas > 0:
            patch["spec"]["maxReplicas"] = max_replicas
        if target_cpu_utilization > 0:
            # `metrics` is an atomic list — a patch replaces it wholesale, so we
            # must read the live HPA and merge rather than clobber any existing
            # memory/custom metrics. Update the CPU Resource metric in place if
            # present, otherwise append a new one.
            hpa = autoscaling_v2().read_namespaced_horizontal_pod_autoscaler(
                hpa_name, namespace
            )
            api_client = k8s_client.ApiClient()
            existing = [
                api_client.sanitize_for_serialization(m)
                for m in (hpa.spec.metrics or [])
            ]
            cpu_metric = {
                "type": "Resource",
                "resource": {
                    "name": "cpu",
                    "target": {
                        "type": "Utilization",
                        "averageUtilization": target_cpu_utilization,
                    },
                },
            }
            merged = []
            replaced = False
            for m in existing:
                if m.get("type") == "Resource" and (m.get("resource") or {}).get("name") == "cpu":
                    merged.append(cpu_metric)
                    replaced = True
                else:
                    merged.append(m)
            if not replaced:
                merged.append(cpu_metric)
            patch["spec"]["metrics"] = merged
        if not patch["spec"]:
            return "ERROR: at least one HPA field must be specified"
        _mutate(autoscaling_v2().patch_namespaced_horizontal_pod_autoscaler, hpa_name, namespace, patch)
        changed = [k for k in ("minReplicas", "maxReplicas", "metrics") if k in patch["spec"]]
        return f"Patched HPA {hpa_name}/{namespace}: updated {', '.join(changed)}"
    return _safe(_run)


@tool
def kubectl_delete_pod(pod_name: str, namespace: str, force: bool = False) -> str:
    """
    Delete a pod to force a restart (the controller will recreate it).
    Use force=True only for pods stuck in Terminating.
    REQUIRES HUMAN APPROVAL before execution.
    """
    def _run():
        body = k8s_client.V1DeleteOptions()
        if force:
            body.grace_period_seconds = 0
        _mutate(core_v1().delete_namespaced_pod, pod_name, namespace, body=body)
        return f"Deleted pod {pod_name} in {namespace}."
    return _safe(_run)


# Binary storage suffixes accepted by the Kubernetes quantity format. Decimal
# suffixes (K/M/G) are deliberately unsupported rather than guessed at, since
# confusing 10G with 10Gi silently provisions the wrong amount.
_STORAGE_UNITS = {"Ki": 1, "Mi": 1024, "Gi": 1024 ** 2, "Ti": 1024 ** 3, "Pi": 1024 ** 4}

# A PVC can only grow, so a typo turning 10Gi into 10Ti provisions 1000x the
# storage and the corresponding bill. Refuse implausible jumps rather than
# trusting a model-supplied number.
PVC_MAX_GROWTH_FACTOR = int(os.getenv("PVC_MAX_GROWTH_FACTOR", "10"))


def _storage_ki(value: str):
    """Normalise a Kubernetes storage quantity to KiB. None if unrecognised."""
    v = str(value or "").strip()
    if not v:
        return None
    try:
        for suffix, factor in _STORAGE_UNITS.items():
            if v.endswith(suffix):
                return int(v[: -len(suffix)]) * factor
        return int(v) / 1024  # bare bytes
    except (ValueError, TypeError):
        return None


@tool
def kubectl_resize_pvc(
    pvc_name: str,
    namespace: str,
    new_size: str,
) -> str:
    """
    Grow a PersistentVolumeClaim's requested storage, e.g. new_size="20Gi".

    Only growth is possible: Kubernetes rejects shrinking a PVC, and expansion
    requires the StorageClass to set allowVolumeExpansion: true. Both conditions
    are checked before any change is attempted. Use binary units (Ki/Mi/Gi/Ti).
    REQUIRES HUMAN APPROVAL before execution.
    """
    def _run():
        want_ki = _storage_ki(new_size)
        if want_ki is None:
            return (
                f"ERROR: could not parse new_size '{new_size}'. "
                "Use a binary quantity such as 20Gi or 500Mi."
            )

        pvc = core_v1().read_namespaced_persistent_volume_claim(pvc_name, namespace)
        current = ((pvc.spec.resources.requests or {}).get("storage")
                   if pvc.spec and pvc.spec.resources else None)
        current_ki = _storage_ki(current)

        if current_ki is None:
            return f"ERROR: PVC {namespace}/{pvc_name} has no parseable current size ({current!r})"
        if want_ki == current_ki:
            return f"No change: {namespace}/{pvc_name} is already {current}"
        if want_ki < current_ki:
            return (
                f"REFUSED: cannot shrink {namespace}/{pvc_name} from {current} to {new_size}. "
                "Kubernetes does not support reducing a PVC. To use less storage, create a "
                "smaller PVC and migrate the data."
            )
        if want_ki > current_ki * PVC_MAX_GROWTH_FACTOR:
            return (
                f"REFUSED: {new_size} is more than {PVC_MAX_GROWTH_FACTOR}x the current "
                f"{current} for {namespace}/{pvc_name}. If this is intended, raise "
                "PVC_MAX_GROWTH_FACTOR or resize in smaller steps."
            )

        # Expansion is only permitted when the backing StorageClass allows it.
        # Checking first turns a confusing API rejection into a clear message.
        sc_name = pvc.spec.storage_class_name if pvc.spec else None
        if sc_name:
            try:
                sc = k8s_client.StorageV1Api().read_storage_class(sc_name)
                if not getattr(sc, "allow_volume_expansion", False):
                    return (
                        f"REFUSED: StorageClass '{sc_name}' does not set "
                        f"allowVolumeExpansion: true, so {namespace}/{pvc_name} cannot be "
                        "resized in place."
                    )
            except ApiException as e:
                return f"ERROR: could not verify StorageClass '{sc_name}' allows expansion — [{e.status}] {e.reason}"

        # Patch only the storage request. Built explicitly so no other spec field
        # can be touched, even if extra keys were supplied upstream.
        _mutate(core_v1().patch_namespaced_persistent_volume_claim,
            pvc_name, namespace,
            {"spec": {"resources": {"requests": {"storage": new_size}}}},
        )
        return (
            f"Resized PVC {namespace}/{pvc_name}: {current} -> {new_size}. "
            "Volume expansion is asynchronous; for filesystem volumes the pod must "
            "restart before the larger size is visible inside the container. "
            "Check `kubectl get pvc -n " + namespace + "` for the updated capacity."
        )
    return _safe(_run)


@tool
def kubectl_apply_manifest(manifest_yaml: str) -> str:
    """
    Apply a Kubernetes manifest (YAML string) to the cluster — create or update.
    Supports: Deployment, StatefulSet, DaemonSet, Service, ConfigMap, Ingress,
    HorizontalPodAutoscaler, and most standard resource types.
    Custom resource application is not supported by this agent.
    REQUIRES HUMAN APPROVAL before execution.
    """
    def _run():
        doc = yaml.safe_load(manifest_yaml)
        kind = doc.get("kind", "")
        name = doc.get("metadata", {}).get("name", "?")
        namespace = doc.get("metadata", {}).get("namespace", "default")

        def _create_or_patch(create_fn, patch_fn, *patch_args):
            try:
                _mutate(create_fn, namespace, doc)
                return f"Created {kind} {name} in {namespace}"
            except ApiException as e:
                if e.status == 409:
                    _mutate(patch_fn, *patch_args, namespace, doc)
                    return f"Updated {kind} {name} in {namespace}"
                raise

        if kind == "Deployment":
            return _create_or_patch(
                apps_v1().create_namespaced_deployment,
                apps_v1().patch_namespaced_deployment, name
            )
        elif kind == "StatefulSet":
            return _create_or_patch(
                apps_v1().create_namespaced_stateful_set,
                apps_v1().patch_namespaced_stateful_set, name
            )
        elif kind == "DaemonSet":
            return _create_or_patch(
                apps_v1().create_namespaced_daemon_set,
                apps_v1().patch_namespaced_daemon_set, name
            )
        elif kind == "ConfigMap":
            return _create_or_patch(
                core_v1().create_namespaced_config_map,
                core_v1().patch_namespaced_config_map, name
            )
        elif kind == "Service":
            return _create_or_patch(
                core_v1().create_namespaced_service,
                core_v1().patch_namespaced_service, name
            )
        elif kind == "Ingress":
            return _create_or_patch(
                networking_v1().create_namespaced_ingress,
                networking_v1().patch_namespaced_ingress, name
            )
        elif kind == "HorizontalPodAutoscaler":
            return _create_or_patch(
                autoscaling_v2().create_namespaced_horizontal_pod_autoscaler,
                autoscaling_v2().patch_namespaced_horizontal_pod_autoscaler, name
            )
        else:
            return (
                f"ERROR: kubectl_apply_manifest does not support kind={kind}. "
                f"Custom resource application is not available through this agent."
            )
    return _safe(_run)


@tool
def kubectl_cordon_node(node_name: str) -> str:
    """
    Cordon a node to prevent new pods from being scheduled on it.
    REQUIRES HUMAN APPROVAL before execution.
    """
    def _run():
        patch = {"spec": {"unschedulable": True}}
        _mutate(core_v1().patch_node, node_name, patch)
        return f"Cordoned node {node_name}."
    return _safe(_run)


@tool
def kubectl_uncordon_node(node_name: str) -> str:
    """
    Uncordon a node to allow scheduling again.
    REQUIRES HUMAN APPROVAL before execution.
    """
    def _run():
        patch = {"spec": {"unschedulable": False}}
        _mutate(core_v1().patch_node, node_name, patch)
        return f"Uncordoned node {node_name}."
    return _safe(_run)


@tool
def kubectl_rollout_restart(
    resource_type: str,
    resource_name: str,
    namespace: str,
) -> str:
    """
    Trigger a rolling restart of a workload (deployment, statefulset, or daemonset).
    This is the safest way to restart all pods in a workload.
    resource_type must be: 'deployment', 'statefulset', or 'daemonset'
    REQUIRES HUMAN APPROVAL before execution.
    """
    def _run():
        from datetime import datetime, timezone
        now = datetime.now(timezone.utc).isoformat()
        patch = {
            "spec": {
                "template": {
                    "metadata": {
                        "annotations": {"kubectl.kubernetes.io/restartedAt": now}
                    }
                }
            }
        }
        if resource_type == "deployment":
            _mutate(apps_v1().patch_namespaced_deployment, resource_name, namespace, patch)
        elif resource_type == "statefulset":
            _mutate(apps_v1().patch_namespaced_stateful_set, resource_name, namespace, patch)
        elif resource_type == "daemonset":
            _mutate(apps_v1().patch_namespaced_daemon_set, resource_name, namespace, patch)
        else:
            return f"ERROR: resource_type must be deployment, statefulset, or daemonset"
        return f"Rolling restart triggered for {resource_type}/{resource_name} in {namespace}."
    return _safe(_run)


@tool
def kubectl_patch_configmap(
    configmap_name: str,
    namespace: str,
    data_json: str,
) -> str:
    """
    Patch specific keys in a ConfigMap's data section.
    data_json: JSON object mapping key names to new values. Unmentioned keys are unchanged.
    Example: data_json='{"log_level": "debug", "timeout_seconds": "30"}'
    REQUIRES HUMAN APPROVAL before execution.
    """
    def _run():
        try:
            data_dict = json.loads(data_json)
        except json.JSONDecodeError as e:
            return f"ERROR: Invalid JSON in data_json: {e}"
        if not isinstance(data_dict, dict):
            return "ERROR: data_json must be a JSON object (dict)"
        patch = {"data": data_dict}
        _mutate(core_v1().patch_namespaced_config_map, configmap_name, namespace, patch)
        return f"Patched ConfigMap {configmap_name}/{namespace}: updated keys {list(data_dict.keys())}"
    return _safe(_run)


@tool
def kubectl_rollback_deployment(
    deployment_name: str,
    namespace: str,
    revision: int = 0,
) -> str:
    """
    Roll back a deployment to a previous revision.
    revision=0 (default) rolls back to the immediately previous revision.
    Use kubectl_rollout_history to see available revisions.
    REQUIRES HUMAN APPROVAL before execution.
    """
    def _run():
        deploy = apps_v1().read_namespaced_deployment(deployment_name, namespace)
        current_rev = int(
            (deploy.metadata.annotations or {}).get("deployment.kubernetes.io/revision", "0")
        )
        target_rev = revision if revision > 0 else (current_rev - 1)
        if target_rev <= 0:
            return f"ERROR: Cannot determine target revision (current={current_rev})"

        rss = apps_v1().list_namespaced_replica_set(namespace).items
        target_rs = None
        for rs in rss:
            for owner in (rs.metadata.owner_references or []):
                if owner.kind == "Deployment" and owner.name == deployment_name:
                    rev = (rs.metadata.annotations or {}).get(
                        "deployment.kubernetes.io/revision", ""
                    )
                    if rev == str(target_rev):
                        target_rs = rs
                        break
            if target_rs:
                break

        if target_rs is None:
            return (
                f"ERROR: No ReplicaSet found for revision {target_rev} of "
                f"{deployment_name}/{namespace}. It may have been garbage-collected."
            )

        patch = {
            "spec": {
                "template": {
                    "spec": {
                        "containers": [
                            {"name": c.name, "image": c.image}
                            for c in (target_rs.spec.template.spec.containers or [])
                        ]
                    }
                }
            }
        }
        _mutate(apps_v1().patch_namespaced_deployment, deployment_name, namespace, patch)
        images = ", ".join(
            f"{c.name}={c.image}" for c in (target_rs.spec.template.spec.containers or [])
        )
        return (
            f"Rolled back {deployment_name}/{namespace} to revision {target_rev}. "
            f"Images: {images}"
        )
    return _safe(_run)


@tool
def kubectl_apply_custom_resource(
    group: str,
    version: str,
    plural: str,
    name: str,
    body_yaml: str,
    namespace: str = "",
) -> str:
    """
    Create or update a CustomResource instance.
    group: API group, e.g. 'cert-manager.io'
    version: API version, e.g. 'v1'
    plural: plural resource name, e.g. 'certificates'
    name: resource name
    body_yaml: full YAML manifest for the custom resource
    namespace: leave empty for cluster-scoped CRDs
    Use kubectl_get_crds to discover available CRDs.
    REQUIRES HUMAN APPROVAL before execution.
    """
    def _run():
        body = yaml.safe_load(body_yaml)
        if namespace:
            try:
                _mutate(custom_objects().create_namespaced_custom_object,
                    group, version, namespace, plural, body
                )
                return f"Created {plural}.{group}/{version} '{name}' in {namespace}"
            except ApiException as e:
                if e.status == 409:
                    _mutate(custom_objects().patch_namespaced_custom_object,
                        group, version, namespace, plural, name, body
                    )
                    return f"Updated {plural}.{group}/{version} '{name}' in {namespace}"
                raise
        else:
            try:
                _mutate(custom_objects().create_cluster_custom_object, group, version, plural, body)
                return f"Created cluster-scoped {plural}.{group}/{version} '{name}'"
            except ApiException as e:
                if e.status == 409:
                    _mutate(custom_objects().patch_cluster_custom_object,
                        group, version, plural, name, body
                    )
                    return f"Updated cluster-scoped {plural}.{group}/{version} '{name}'"
                raise
    return _safe(_run)


@tool
def kubectl_delete_resource(
    resource_type: str,
    resource_name: str,
    namespace: str = "default",
) -> str:
    """
    Delete a Kubernetes resource. Supported resource_type values:
    deployment, statefulset, daemonset, service, configmap, ingress, hpa,
    replicaset, job, cronjob.
    Use kubectl_delete_pod to delete pods.
    REQUIRES HUMAN APPROVAL before execution.
    """
    def _run():
        rt = resource_type.lower()
        body = k8s_client.V1DeleteOptions()
        if rt == "deployment":
            _mutate(apps_v1().delete_namespaced_deployment, resource_name, namespace, body=body)
        elif rt == "statefulset":
            _mutate(apps_v1().delete_namespaced_stateful_set, resource_name, namespace, body=body)
        elif rt == "daemonset":
            _mutate(apps_v1().delete_namespaced_daemon_set, resource_name, namespace, body=body)
        elif rt == "service":
            _mutate(core_v1().delete_namespaced_service, resource_name, namespace, body=body)
        elif rt == "configmap":
            _mutate(core_v1().delete_namespaced_config_map, resource_name, namespace, body=body)
        elif rt == "ingress":
            _mutate(networking_v1().delete_namespaced_ingress, resource_name, namespace, body=body)
        elif rt == "hpa":
            _mutate(autoscaling_v2().delete_namespaced_horizontal_pod_autoscaler,
                resource_name, namespace, body=body
            )
        elif rt == "replicaset":
            _mutate(apps_v1().delete_namespaced_replica_set, resource_name, namespace, body=body)
        else:
            return (
                f"ERROR: unsupported resource_type '{resource_type}'. "
                f"Supported: deployment, statefulset, daemonset, service, configmap, "
                f"ingress, hpa, replicaset. "
                f"For CRD instances use kubectl_delete_custom_resource."
            )
        return f"Deleted {resource_type}/{resource_name} in {namespace}."
    return _safe(_run)


@tool
def kubectl_delete_custom_resource(
    group: str,
    version: str,
    plural: str,
    name: str,
    namespace: str = "",
) -> str:
    """
    Delete a CustomResource instance (CRD instance).

    Use this to remove an operator's custom resource — e.g. deleting the
    top-level CR that an operator reconciles. Deleting standard resources
    (Deployments/Pods/etc.) is futile while the owning CR still exists, since
    the operator recreates them.

    group: API group, e.g. 'langchain.com'
    version: API version, e.g. 'v1alpha1'
    plural: plural resource name, e.g. 'langgraphplatforms'
    name: resource name
    namespace: leave empty for cluster-scoped CRDs
    Use kubectl_get_crds / kubectl_get_custom_resources to discover coordinates.
    REQUIRES HUMAN APPROVAL before execution.
    """
    def _run():
        if namespace:
            _mutate(custom_objects().delete_namespaced_custom_object,
                group, version, namespace, plural, name
            )
            return f"Deleted {plural}.{group}/{version} '{name}' in {namespace}"
        _mutate(custom_objects().delete_cluster_custom_object, group, version, plural, name)
        return f"Deleted cluster-scoped {plural}.{group}/{version} '{name}'"
    return _safe(_run)


@tool
def kubectl_scale_bulk(targets_json: str) -> str:
    """
    Scale multiple deployments or statefulsets in one operation.
    targets_json: JSON array of objects with keys:
      - deployment_name (str)
      - namespace (str)
      - replicas (int)
      - kind (str, optional): "deployment" (default) or "statefulset"
    Example:
      '[{"deployment_name":"web","namespace":"prod","replicas":0},
        {"deployment_name":"api","namespace":"prod","replicas":0,"kind":"statefulset"}]'
    REQUIRES HUMAN APPROVAL before execution.
    """
    def _run():
        try:
            targets = json.loads(targets_json)
        except json.JSONDecodeError as e:
            return f"ERROR: Invalid JSON — {e}"
        results = []
        for t in targets:
            name = t.get("deployment_name") or t.get("name", "")
            ns = t.get("namespace", "default")
            replicas = t.get("replicas", 0)
            kind = t.get("kind", "deployment").lower()
            try:
                patch = {"spec": {"replicas": replicas}}
                if kind == "statefulset":
                    _mutate(apps_v1().patch_namespaced_stateful_set, name, ns, patch)
                else:
                    _mutate(apps_v1().patch_namespaced_deployment_scale, name, ns, patch)
                results.append(f"✓ {kind}/{name} in {ns} → {replicas} replicas")
            except ApiException as e:
                results.append(f"✗ {kind}/{name} in {ns}: [{e.status}] {e.reason}")
        return "\n".join(results) if results else "No targets provided."
    return _safe(_run)


# One approval click executes the whole batch, and the approval payload renders
# as a stringified interrupt, so an unbounded list is both unreviewable and
# unrecoverable. Cap it and make the caller split larger deletions.
BULK_DELETE_MAX = int(os.getenv("BULK_DELETE_MAX", "25"))

# The agent runs inside the cluster it operates on. Deleting from these would
# take out the control plane or the agent itself, so they are refused outright
# rather than left to prompt discipline.
PROTECTED_NAMESPACES = {
    ns.strip() for ns in os.getenv(
        "PROTECTED_NAMESPACES",
        "kube-system,kube-public,kube-node-lease,sre-agent",
    ).split(",") if ns.strip()
}


@tool
def kubectl_delete_resources_bulk(targets_json: str) -> str:
    """
    Delete multiple Kubernetes resources in one operation.
    targets_json: JSON array of objects with keys:
      - resource_type (str): deployment, statefulset, daemonset, service, configmap,
                             ingress, hpa, pvc, pod, or "custom" for a CRD instance
      - resource_name (str)
      - namespace (str, default "default"; empty for cluster-scoped custom resources)
      - group, version, plural (str): REQUIRED when resource_type is "custom"
    Example:
      '[{"resource_type":"deployment","resource_name":"web","namespace":"prod"},
        {"resource_type":"pvc","resource_name":"data-0","namespace":"prod"},
        {"resource_type":"custom","group":"langchain.com","version":"v1alpha1",
         "plural":"langgraphplatforms","resource_name":"lgp","namespace":"prod"}]'
    REQUIRES HUMAN APPROVAL before execution.
    """
    def _run():
        try:
            targets = json.loads(targets_json)
        except json.JSONDecodeError as e:
            return f"ERROR: Invalid JSON — {e}"

        if not isinstance(targets, list):
            return "ERROR: targets_json must be a JSON array"
        if len(targets) > BULK_DELETE_MAX:
            return (
                f"REFUSED: {len(targets)} targets exceeds BULK_DELETE_MAX ({BULK_DELETE_MAX}). "
                "A single approval should not delete more than that. Split the request into "
                "smaller batches so each one can actually be reviewed."
            )

        # Reject the whole batch if any target is protected, rather than deleting
        # part of it. A partially-applied destructive batch is worse than none.
        blocked = sorted({
            t.get("namespace", "default") for t in targets
            if isinstance(t, dict) and t.get("namespace", "default") in PROTECTED_NAMESPACES
        })
        if blocked:
            return (
                f"REFUSED: batch targets protected namespace(s): {', '.join(blocked)}. "
                "Nothing was deleted. Protected namespaces are "
                f"{', '.join(sorted(PROTECTED_NAMESPACES))} (override with PROTECTED_NAMESPACES)."
            )

        body = k8s_client.V1DeleteOptions()
        results = []
        for t in targets:
            rt = t.get("resource_type", "").lower()
            name = t.get("resource_name", "")
            ns = t.get("namespace", "default")
            try:
                if rt == "deployment":
                    _mutate(apps_v1().delete_namespaced_deployment, name, ns, body=body)
                elif rt == "statefulset":
                    _mutate(apps_v1().delete_namespaced_stateful_set, name, ns, body=body)
                elif rt == "daemonset":
                    _mutate(apps_v1().delete_namespaced_daemon_set, name, ns, body=body)
                elif rt == "service":
                    _mutate(core_v1().delete_namespaced_service, name, ns, body=body)
                elif rt == "configmap":
                    _mutate(core_v1().delete_namespaced_config_map, name, ns, body=body)
                elif rt == "ingress":
                    _mutate(networking_v1().delete_namespaced_ingress, name, ns, body=body)
                elif rt == "hpa":
                    _mutate(autoscaling_v2().delete_namespaced_horizontal_pod_autoscaler, name, ns, body=body)
                elif rt == "pvc":
                    _mutate(core_v1().delete_namespaced_persistent_volume_claim, name, ns, body=body)
                elif rt == "pod":
                    _mutate(core_v1().delete_namespaced_pod, name, ns, body=body)
                elif rt == "custom":
                    group = t.get("group", "")
                    version = t.get("version", "")
                    plural = t.get("plural", "")
                    if not (group and version and plural):
                        results.append(
                            f"✗ custom/{name}: requires group, version, and plural"
                        )
                        continue
                    if ns:
                        _mutate(custom_objects().delete_namespaced_custom_object,
                            group, version, ns, plural, name
                        )
                    else:
                        _mutate(custom_objects().delete_cluster_custom_object,
                            group, version, plural, name
                        )
                    results.append(
                        f"✓ deleted {plural}.{group}/{name}" + (f" in {ns}" if ns else "")
                    )
                    continue
                else:
                    results.append(f"✗ unsupported resource_type '{rt}'")
                    continue
                results.append(f"✓ deleted {rt}/{name} in {ns}")
            except ApiException as e:
                results.append(f"✗ {rt}/{name} in {ns}: [{e.status}] {e.reason}")
        return "\n".join(results) if results else "No targets provided."
    return _safe(_run)


@tool
def kubectl_restore_restart_annotation(deployment_name: str, namespace: str, annotation: str | None) -> str:
    """Restore a deployment's restart annotation; may trigger a new rollout."""
    def apply():
        patch = {"spec": {"template": {"metadata": {"annotations": {_RESTART_ANNOTATION: annotation}}}}}
        _mutate(apps_v1().patch_namespaced_deployment, deployment_name, namespace, patch)
        return f"Restored restart annotation on {namespace}/{deployment_name}."
    return _safe(apply)
