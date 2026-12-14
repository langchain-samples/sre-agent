"""Read-only namespaced audits, split into collection and pure finding classification."""

from __future__ import annotations

from collections.abc import Iterable
from datetime import UTC, datetime

from schemas import Finding, Severity
from tools.k8s_client import apps_v1, batch_v1, core_v1
from tools.kubernetes_batch import job_terminal_condition
from tools.kubernetes_hygiene import selector_matches
from tools.kubernetes_security import audit_containers, uses_latest_image

AUDIT_STARTUP_GRACE_SECONDS = 300

# Reasons only these audits emit. A failed audit read must not close them.
DETECTOR_REASONS = frozenset({
    "JobFailed", "CronJobRunFailed", "MissingProbes", "SingleReplica",
    "PrivilegedContainer", "LatestImageTag", "NoReadyEndpoints",
    "SelectorMismatch", "PVCPending",
})


def audit_namespaces() -> list[str]:
    """Explicit namespaces for scheduled audits (``AUDIT_NAMESPACES``); empty disables them."""
    import os

    return [ns.strip() for ns in os.getenv("AUDIT_NAMESPACES", "").split(",") if ns.strip()]


def collect_audit_evidence(namespaces: Iterable[str]) -> list[dict]:
    """Project API objects onto the fields consumed by the audits. API errors propagate."""
    namespaces = sorted(set(namespaces))
    if not namespaces:
        return []
    if any(not ns or ns == "--all-namespaces" for ns in namespaces):
        raise ValueError("Audit scope must be an explicit namespace")
    core, apps, batch = core_v1(), apps_v1(), batch_v1()
    now = datetime.now(UTC)
    evidence = []
    for ns in namespaces:

        def add(kind, obj, *, ns=ns, **fields):
            evidence.append(
                dict(namespace=ns, kind=kind, name=obj.metadata.name, **fields)
            )

        def past_grace(obj):
            created = obj.metadata.creation_timestamp
            return (
                created is not None
                and (now - created).total_seconds() >= AUDIT_STARTUP_GRACE_SECONDS
            )

        jobs = batch.list_namespaced_job(ns).items
        for job in jobs:
            add("Job", job, terminal=job_terminal_condition(job))
        for cron in batch.list_namespaced_cron_job(ns).items:
            completed = [
                job
                for job in jobs
                if job_terminal_condition(job)
                and any(
                    owner.uid == cron.metadata.uid and owner.controller
                    for owner in (job.metadata.owner_references or [])
                )
            ]
            latest = max(
                completed,
                key=lambda j: (j.metadata.creation_timestamp, j.metadata.name),
                default=None,
            )
            add(
                "CronJob",
                cron,
                terminal=job_terminal_condition(latest) if latest else None,
            )

        for kind, workloads in (
            ("Deployment", apps.list_namespaced_deployment(ns).items),
            ("StatefulSet", apps.list_namespaced_stateful_set(ns).items),
        ):
            for workload in workloads:
                containers = workload.spec.template.spec.containers or []
                add(
                    kind,
                    workload,
                    replicas=workload.spec.replicas,
                    missing_probes=any(
                        c.liveness_probe is None or c.readiness_probe is None
                        for c in containers
                    ),
                )

        pods = core.list_namespaced_pod(ns).items
        for pod in pods:
            containers = audit_containers(pod.spec)
            add(
                "Pod",
                pod,
                privileged=any(
                    c.security_context and c.security_context.privileged
                    for c in containers
                ),
                latest_image=any(uses_latest_image(c.image) for c in containers),
            )

        endpoints = {
            ep.metadata.name: ep for ep in core.list_namespaced_endpoints(ns).items
        }
        for svc in core.list_namespaced_service(ns).items:
            if (
                not svc.spec.selector
                or svc.spec.type == "ExternalName"
                or not past_grace(svc)
            ):
                continue
            ep = endpoints.get(svc.metadata.name)
            add(
                "Service",
                svc,
                matched=any(
                    selector_matches(pod.metadata.labels, svc.spec.selector)
                    and pod.status.phase not in {"Succeeded", "Failed"}
                    and pod.metadata.deletion_timestamp is None
                    for pod in pods
                ),
                ready_endpoints=bool(
                    ep and any(part.addresses for part in (ep.subsets or []))
                ),
            )

        # A claim without any Pod may intentionally wait for its first consumer.
        # Warn on unbound claims once a live Pod references them, or the controller
        # explicitly reports a provisioning error (e.g. a missing StorageClass).
        consumed = {
            vol.persistent_volume_claim.claim_name
            for pod in pods
            if pod.status.phase not in {"Succeeded", "Failed"}
            for vol in (pod.spec.volumes or [])
            if vol.persistent_volume_claim
        }
        failed_claims = {
            event.involved_object.uid
            for event in core.list_namespaced_event(
                ns, field_selector="type=Warning"
            ).items
            if event.involved_object.kind == "PersistentVolumeClaim"
            and event.reason == "ProvisioningFailed"
        }
        for pvc in core.list_namespaced_persistent_volume_claim(ns).items:
            add(
                "PersistentVolumeClaim",
                pvc,
                pending=pvc.status.phase == "Pending"
                and past_grace(pvc)
                and (
                    pvc.metadata.name in consumed or pvc.metadata.uid in failed_claims
                ),
            )
    return sorted(
        evidence, key=lambda obj: (obj["namespace"], obj["kind"], obj["name"])
    )


def classify_audit_evidence(evidence: Iterable[dict]) -> list[Finding]:
    findings = []
    for obj in evidence:
        kind, namespace, name = obj["kind"], obj["namespace"], obj["name"]

        def add(
            reason: str,
            detail: str,
            *,
            severity: Severity = "warning",
            namespace=namespace,
            kind=kind,
            name=name,
        ):
            findings.append(
                Finding(
                    namespace=namespace,
                    kind=kind,
                    resource_name=name,
                    reason=reason,
                    severity=severity,
                    title=f"{reason}: {namespace}/{name}",
                    detail=detail,
                )
            )

        if kind in {"Job", "CronJob"} and obj["terminal"] == "Failed":
            add(
                "JobFailed" if kind == "Job" else "CronJobRunFailed",
                "The Job failed."
                if kind == "Job"
                else "The most recent terminal owned Job failed.",
            )
        if kind in {"Deployment", "StatefulSet"} and obj["missing_probes"]:
            add("MissingProbes", "A container lacks a readiness or liveness probe.")
        if kind == "Deployment" and obj["replicas"] == 1:
            add("SingleReplica", "The Deployment has one desired replica.")
        if kind == "Pod":
            if obj["privileged"]:
                add("PrivilegedContainer", "A container uses privileged mode.")
            if obj["latest_image"]:
                add("LatestImageTag", "A container uses an unpinned latest tag.")
        if kind == "Service" and not obj["ready_endpoints"]:
            if obj["matched"]:
                add(
                    "NoReadyEndpoints",
                    "The selector matches a Pod but no endpoints are ready.",
                )
            else:
                add(
                    "SelectorMismatch",
                    "No live Pod matches the service selector and no endpoints are ready.",
                )
        if kind == "PersistentVolumeClaim" and obj["pending"]:
            add(
                "PVCPending",
                "The claim is still pending after its startup grace period.",
            )
    return findings


def run_detectors(namespaces: Iterable[str]) -> list[Finding]:
    return classify_audit_evidence(collect_audit_evidence(namespaces))


def classify_collected_pods(data: dict) -> list[Finding]:
    """Give scheduler-classified unhealthy pods typed finding identities."""
    findings = []
    for pod in data["unhealthy_pods"]:
        reason = pod["status"].removeprefix("Restarted/")
        if pod.get("last_termination") == "OOMKilled" and reason in {
            "CrashLoopBackOff",
            "Failed",
            "NotReady",
        }:
            reason = "OOMKilled"
        ns, name = pod["namespace"], pod["name"]
        findings.append(
            Finding(
                kind="Pod",
                namespace=ns,
                resource_name=name,
                reason=reason,
                severity="critical",
                title=f"{reason}: {ns}/{name}",
                detail=f"The scheduler classified the Pod as {pod['status']}.",
            )
        )
    return findings
