"""Scheduled checks include the deterministic audits, and a failed audit read
never closes the findings those audits own."""
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace as NS

import detectors
import scheduler
from monitor_state import StoredFinding, fingerprint
from schemas import Finding, HealthReport
from tools import forecast, observability


def finding(**kwargs):
    base = {"kind": "Deployment", "namespace": "shop", "resource_name": "api", "severity": "warning",
                "title": "t", "detail": "d", "reason": "SingleReplica"}
    return Finding(**{**base, **kwargs})


def stub_collection(monkeypatch, *, model_findings=()):
    monkeypatch.setattr(scheduler, "_collect_cluster_data", lambda: {"unhealthy_pods": []})
    monkeypatch.setattr(forecast, "forecast_findings", lambda data, db: ([], []))
    monkeypatch.setattr(observability, "scheduled_burns", list)
    monkeypatch.setattr(scheduler, "_format_snapshot", lambda raw: "snapshot")
    monkeypatch.setattr(scheduler, "_analyse_snapshot", lambda snapshot: HealthReport(
        overall_severity="info", summary="ok", findings=list(model_findings)))


def test_audits_are_off_without_explicit_namespaces(monkeypatch):
    monkeypatch.delenv("AUDIT_NAMESPACES", raising=False)
    stub_collection(monkeypatch)
    monkeypatch.setattr(detectors, "run_detectors", lambda ns: (_ for _ in ()).throw(AssertionError))
    report, data = scheduler.run_structured_health_check()
    assert report.findings == [] and "detector_error" not in data


def test_detector_findings_reach_the_report_without_model_downgrade(monkeypatch):
    monkeypatch.setenv("AUDIT_NAMESPACES", "shop, payments")
    stub_collection(monkeypatch, model_findings=[finding(severity="info")])
    seen = []
    monkeypatch.setattr(detectors, "run_detectors", lambda ns: seen.append(ns) or [finding()])
    report, _ = scheduler.run_structured_health_check()
    assert seen == [["shop", "payments"]]
    assert [(f.reason, f.severity) for f in report.findings] == [("SingleReplica", "warning")]


class FakeDB:
    available = True

    def __init__(self, stored):
        self.stored, self.applied = stored, None

    def next_check_number(self):
        return 1

    def load_tracked_findings(self):
        return self.stored

    def apply_diff(self, diff, now):
        self.applied = diff

    def decisions_since(self, since):
        return []


def test_failed_audit_read_does_not_resolve_audit_findings(monkeypatch):
    monkeypatch.setenv("AUDIT_NAMESPACES", "shop")
    stub_collection(monkeypatch)

    def broken(ns):
        raise ConnectionError("apiserver unavailable")

    monkeypatch.setattr(detectors, "run_detectors", broken)
    earlier = datetime.now(UTC) - timedelta(hours=1)
    audit_fp = fingerprint(finding())
    pod_fp = fingerprint(finding(kind="Pod", resource_name="web-1", reason="CrashLoopBackOff"))
    db = FakeDB({fp: StoredFinding(fingerprint=fp, severity="warning", namespace="shop",
                                   first_seen=earlier, last_seen=earlier, times_seen=1)
                 for fp in (audit_fp, pod_fp)})
    sched = scheduler.MonitoringScheduler(agent=None, notifier=NS(enabled=False), db=db)
    sched._do_check("session")

    assert db.applied is not None
    # The pod finding came from a successful read, so its absence is a resolution.
    assert [r.fingerprint for r in db.applied.resolved] == [pod_fp]
