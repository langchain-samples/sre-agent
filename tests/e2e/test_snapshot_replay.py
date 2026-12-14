import json
from datetime import timedelta

import pytest

from .cases import EXPECTED, check_findings
from .snapshot_support import REPLAY_NOW, replay
from .test_kind_detection import SNAPSHOTS


@pytest.mark.parametrize("scenario", EXPECTED)
def test_snapshot_contract(scenario, monkeypatch):
    import scheduler
    from detectors import classify_audit_evidence, classify_collected_pods
    from monitor_state import StoredFinding, diff_report, fingerprint
    from schemas import HealthReport

    record = json.loads((SNAPSHOTS / f"{scenario}.json").read_text())
    assert record["version"] == 1
    assert all(not e["message"] for e in record["collected"]["events"])
    monkeypatch.setattr(scheduler, "POD_STARTUP_GRACE_MINUTES", 0)
    data = replay(record)
    later = replay(record, REPLAY_NOW + timedelta(days=1000))
    assert data == later
    assert {p["name"] for p in data["unhealthy_pods"]} == {
        p["name"] for p in record["collected"]["unhealthy_pods"]
    }

    ns = f"e2e-{scenario}"
    findings = classify_collected_pods(data) + classify_audit_evidence(record["audit"])
    check_findings(scenario, ns, findings)
    text = scheduler._format_snapshot(data)
    assert "=== NODES ===" in text
    if data["unhealthy_pods"]:
        assert "UNHEALTHY PODS" in text
        for pod in data["unhealthy_pods"]:
            assert f"{ns}/{pod['name']}" in text and pod["status"] in text
    else:
        assert "UNHEALTHY PODS" not in text

    report = HealthReport(
        summary="fixture replay",
        findings=findings,
        overall_severity=(
            "critical" if data["unhealthy_pods"] else "warning" if findings else "ok"
        ),
    )
    fingerprints = {fingerprint(f) for f in findings}
    diff = diff_report(report, {}, now=REPLAY_NOW)
    assert {d.fingerprint for d in diff.new} == fingerprints
    stored = {
        d.fingerprint: StoredFinding(
            fingerprint=d.fingerprint,
            severity=d.finding.severity,
            first_seen=d.first_seen,
            times_seen=d.times_seen,
        )
        for d in diff.new
    }
    repeat = diff_report(report, stored, now=REPLAY_NOW + timedelta(minutes=1))
    assert not repeat.new and not repeat.escalated
    assert {d.fingerprint for d in repeat.ongoing} == fingerprints
    recovered = HealthReport(overall_severity="ok", summary="fixture recovery")
    assert {
        d.fingerprint for d in diff_report(recovered, stored).resolved
    } == fingerprints


def test_audit_does_not_mark_pinned_images_or_scaled_down_deployments():
    from detectors import classify_audit_evidence, run_detectors
    from tools.kubernetes_security import uses_latest_image

    assert not uses_latest_image("registry:5000/image:latest@sha256:" + "a" * 64)
    assert uses_latest_image("registry:5000/image")
    assert not classify_audit_evidence(
        [
            {
                "namespace": "test",
                "kind": "Deployment",
                "name": "paused",
                "replicas": 0,
                "missing_probes": False,
            }
        ]
    )
    assert run_detectors([]) == []
