import json
import time
from datetime import UTC, datetime
from pathlib import Path

import pytest

from .cases import EXPECTED, check_findings
from .snapshot_support import capture

MANIFESTS = Path(__file__).parent / "manifests"
SNAPSHOTS = MANIFESTS.parent.parent / "fixtures" / "snapshots"


def wait_for(description, predicate, timeout=110):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if predicate():
            return
        time.sleep(1)
    pytest.fail(f"Timed out waiting for {description}")


def wait_for_fault(scenario, ns, kubectl):
    def objects(resource):
        return json.loads(kubectl("-n", ns, "get", resource, "-o", "json"))["items"]

    def condition(resource, key, value="True", count=1):
        return (
            sum(
                any(
                    cond["type"] == key and cond["status"] == value
                    for cond in obj["status"].get("conditions", [])
                )
                for obj in objects(resource)
            )
            >= count
        )

    def pod_reason(field, why):
        return any(
            state.get(field, {}).get("reason") == why
            for obj in objects("pods")
            for c in obj["status"].get("containerStatuses", [])
            for state in [c.get("state", {}), c.get("lastState", {})]
        )

    checks = {
        "crashloop": lambda: pod_reason("waiting", "CrashLoopBackOff"),
        "oom": lambda: pod_reason("terminated", "OOMKilled"),
        "imagepull": lambda: pod_reason("waiting", "ImagePullBackOff"),
        "pending": lambda: condition("pods", "PodScheduled", "False"),
        "jobs": lambda: condition("jobs", "Failed"),
        "security": lambda: condition("pods", "Ready"),
        "reliability": lambda: condition("deployments", "Available"),
        "selector": lambda: (
            condition("pods", "Ready")
            and any(
                not any(s.get("addresses") for s in obj.get("subsets", []))
                for obj in objects("endpoints")
                if obj["metadata"]["name"] == "workload"
            )
        ),
        "pvc": lambda: (
            condition("pods", "PodScheduled", "False")
            and any(obj["status"].get("phase") == "Pending" for obj in objects("pvc"))
        ),
        "healthy": lambda: (
            condition("pods", "Ready", count=2)
            and any(
                sum(len(s.get("addresses", [])) for s in obj.get("subsets", [])) == 2
                for obj in objects("endpoints")
                if obj["metadata"]["name"] == "workload"
            )
        ),
    }
    wait_for(
        f"{ns} Kubernetes condition",
        checks[scenario],
        timeout=150 if scenario == "jobs" else 110,
    )


@pytest.mark.e2e
@pytest.mark.parametrize("scenario", EXPECTED)
def test_kind_detection(scenario, sandbox, monkeypatch, request):
    import detectors
    import scheduler
    from tools.k8s_client import core_v1

    # Wait for the fixture's real API condition instead of spending production
    # grace intervals in CI. Offline replay uses the same explicit time policy.
    monkeypatch.setattr(scheduler, "POD_STARTUP_GRACE_MINUTES", 0)
    monkeypatch.setattr(detectors, "AUDIT_STARTUP_GRACE_SECONDS", 0)
    apply, kubectl = sandbox
    ns = apply(scenario, MANIFESTS / f"{scenario}.yaml")
    wait_for_fault(scenario, ns, kubectl)
    cluster = scheduler._collect_cluster_data()
    assert not any(e.startswith("pods:") for e in cluster["errors"]), cluster["errors"]
    pods = [{**p} for p in cluster["unhealthy_pods"] if p["namespace"] == ns]
    detected = detectors.classify_collected_pods({"unhealthy_pods": pods})
    detected += detectors.run_detectors([ns])
    check_findings(scenario, ns, detected)

    if request.config.getoption("--record-snapshots"):
        raw_pods = core_v1().list_namespaced_pod(ns).items
        audit = detectors.collect_audit_evidence([ns])
        assert raw_pods
        record = capture(cluster, raw_pods, audit, ns, datetime.now(UTC))
        (SNAPSHOTS / f"{scenario}.json").write_text(
            json.dumps(record, indent=2, sort_keys=True) + "\n"
        )
