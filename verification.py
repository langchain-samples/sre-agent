"""Bounded verification of deployment rollouts and supported finding signals."""
from __future__ import annotations

import asyncio
import logging
import os
from dataclasses import dataclass

from tools.k8s_client import apps_v1, core_v1
from tools.kubernetes_write import _controller, _REQUEST_TIMEOUT

log = logging.getLogger(__name__)
on_verified = []  # integration callbacks: (fingerprint, tool_name, tool_args)
_RUNTIME_FAILURES = frozenset({"crashloopbackoff", "oomkilled", "imagepullbackoff", "errimagepull"})


@dataclass(frozen=True)
class Snapshot:
    ready: bool
    restarts: dict[str, int]
    failures: frozenset[str]
    uid: str
    replicas: int


def verify_window() -> int:
    minutes = int(os.getenv("VERIFY_WINDOW_MINUTES", "10"))
    if not 1 <= minutes <= 60:
        raise ValueError("VERIFY_WINDOW_MINUTES must be between 1 and 60")
    return minutes


def observe(namespace: str, name: str) -> Snapshot:
    deployment = apps_v1().read_namespaced_deployment(name, namespace, _request_timeout=_REQUEST_TIMEOUT)
    owned = {
        rs.metadata.uid for rs in apps_v1().list_namespaced_replica_set(namespace, _request_timeout=_REQUEST_TIMEOUT).items
        if (ref := _controller(rs, "Deployment")) and ref.uid == deployment.metadata.uid
    }
    pods = [
        pod for pod in core_v1().list_namespaced_pod(namespace, _request_timeout=_REQUEST_TIMEOUT).items
        if not pod.metadata.deletion_timestamp and (ref := _controller(pod, "ReplicaSet")) and ref.uid in owned
    ]
    restarts = {}
    failures = set()
    pod_readiness = True
    for pod in pods:
        statuses = (pod.status.container_statuses or []) + (pod.status.init_container_statuses or [])
        restarts[pod.metadata.uid] = sum(c.restart_count or 0 for c in statuses)
        for c in statuses:
            for state in (c.state, c.last_state):
                for field in ("waiting", "terminated"):
                    condition = getattr(state, field, None)
                    if condition and condition.reason:
                        failures.add(condition.reason.lower())
        pod_readiness &= any(c.type == "Ready" and c.status == "True" for c in pod.status.conditions or [])
    desired = deployment.spec.replicas or 0
    status = deployment.status
    ready = bool(
        desired and len(pods) >= desired and pod_readiness
        and (status.observed_generation or 0) >= deployment.metadata.generation
        and status.updated_replicas == desired and status.available_replicas == desired
        and status.replicas == desired
    )
    return Snapshot(ready, restarts, frozenset(failures), deployment.metadata.uid, desired)


def signal_active(snapshot: Snapshot, reason: str) -> bool | None:
    reason = reason.lower().replace("-", "")
    if reason in {"notready", "deploymentnotready", "replicasmismatch", "rolloutstalled", "unavailable"}:
        return not snapshot.ready
    if reason in _RUNTIME_FAILURES:
        return reason in snapshot.failures
    return None


def match_finding(db, snapshot: Snapshot, namespace: str, name: str) -> dict | None:
    if not db or not db.available:
        return None
    # Do not guess if more than one finding has a currently active symptom.
    candidates = [f for f in db.verification_findings(namespace, name) if signal_active(snapshot, f["reason"]) is True]
    return candidates[0] if len(candidates) == 1 else None


async def watch(namespace: str, name: str, baseline: Snapshot, *, finding: dict | None = None,
                expected_replicas: int | None = None, window_seconds: float | None = None,
                interval_seconds: float = 10) -> tuple[bool, str]:
    """Require consecutive healthy samples, matching UID and no new restarts."""
    window = verify_window() * 60 if window_seconds is None else window_seconds
    previous = baseline.restarts
    consecutive = 0
    try:
        async with asyncio.timeout(window):
            while True:
                try:
                    sample = await asyncio.to_thread(observe, namespace, name)
                    if sample.uid != baseline.uid:
                        return False, "workload identity changed"
                    increased = any(n > previous.get(uid, 0) for uid, n in sample.restarts.items())
                    previous = sample.restarts
                    original_clear = not finding or signal_active(sample, finding["reason"]) is False
                    # Reject common runtime failures even if readiness remains nominal.
                    healthy = (sample.ready and not increased and original_clear and not (_RUNTIME_FAILURES & sample.failures)
                               and (expected_replicas is None or sample.replicas == expected_replicas))
                    consecutive = consecutive + 1 if healthy else 0
                    if consecutive >= 2:
                        return True, "rollout ready, original signal clear where tracked, and restart counts stable"
                except Exception as exc:
                    log.debug("Verification sample failed (%s)", type(exc).__name__)
                    consecutive = 0
                await asyncio.sleep(interval_seconds)
    except TimeoutError:
        return False, "workload or the original condition did not stabilize before the verification deadline"
