"""Integration tests for persistence.py against a real Postgres.

Skipped unless TEST_DATABASE_URL is set, e.g.:

    docker run --rm -d --name pg -p 55433:5432 \\
      -e POSTGRES_PASSWORD=testpw -e POSTGRES_USER=sre_agent \\
      -e POSTGRES_DB=sre_agent postgres:16-alpine
    TEST_DATABASE_URL=postgresql://sre_agent:testpw@127.0.0.1:55433/sre_agent \\
      python -m pytest tests/test_persistence.py

These cover the SQL that is easy to get subtly wrong: the finding_state upsert's
first_seen CASE expression, make_interval, = ANY(...), and the atomic counter.
"""
from __future__ import annotations

import os
from datetime import datetime, timedelta, timezone

import pytest

from monitor_state import StoredFinding, diff_report, fingerprint
from persistence import NullDatabase, PostgresDatabase, init_persistence
from schemas import Finding, HealthReport

TEST_DSN = os.getenv("TEST_DATABASE_URL", "")

pytestmark = pytest.mark.skipif(
    not TEST_DSN, reason="TEST_DATABASE_URL not set"
)

# Production retention is relative to Postgres now(); a fixed calendar date
# stops testing the intended recent-history behavior once it ages past seven days.
NOW = datetime.now(timezone.utc) - timedelta(days=1)


@pytest.fixture(scope="module")
def db():
    _ck, _st, database = init_persistence(TEST_DSN)
    if not isinstance(database, PostgresDatabase):
        pytest.skip("could not reach TEST_DATABASE_URL")
    yield database
    database.close()


@pytest.fixture(autouse=True)
def clean(db):
    """Each test starts from an empty schema."""
    with db._pool.connection() as conn:
        conn.execute(
            "TRUNCATE sessions, hitl_audit, finding_state, monitor_reports, "
            "monitor_meta, resolution_memory, pending_action_approvals, "
            "verification_outcomes, autonomy_claims, autonomy_disabled"
        )
    yield


def finding(severity="critical", resource_name="api-6b474476c4-6nqxr",
            reason="CrashLoopBackOff", title="CrashLoopBackOff on api"):
    return Finding(severity=severity, title=title, detail="d", namespace="prod",
                   kind="Pod", resource_name=resource_name, reason=reason)


def report(*findings, severity="critical"):
    return HealthReport(overall_severity=severity, summary="s", findings=list(findings))


# ---------------------------------------------------------------------------
# Sessions
# ---------------------------------------------------------------------------

SESSION = {
    "id": "slack-1234.5678", "thread_id": "slack-1234.5678", "status": "interrupted",
    "source": "slack", "pending_decisions": 3,
    "pending_actions": [
        {"name": "kubectl_scale_deployment", "args": {"name": "api", "replicas": 5}}
    ],
    "interrupt_data": ["Interrupt(...)"], "last_response": "",
    "slack_message_ts": "111.222", "slack_channel": "C123", "slack_thread_ts": "333.444",
}


def test_session_round_trips_including_jsonb(db):
    db.save_session(SESSION)
    got = db.load_session(SESSION["id"])
    assert got["status"] == "interrupted"
    assert got["pending_decisions"] == 3
    assert got["pending_actions"][0]["args"]["replicas"] == 5
    assert got["slack_channel"] == "C123"


def test_saving_the_same_session_updates_in_place(db):
    db.save_session(SESSION)
    db.save_session({**SESSION, "status": "done", "last_response": "scaled"})
    got = db.load_session(SESSION["id"])
    assert got["status"] == "done"
    assert got["last_response"] == "scaled"


def test_missing_session_is_none(db):
    assert db.load_session("nope") is None


# ---------------------------------------------------------------------------
# Audit log
# ---------------------------------------------------------------------------

def test_audit_rows_are_recorded_newest_first(db):
    db.record_decision(session_id="s1", decision="approve", actor="eric",
                       actor_id="U123", source="slack",
                       tool_name="kubectl_scale_deployment",
                       tool_args={"name": "api", "replicas": 5}, result="ok")
    db.record_decision(session_id="s1", decision="approve-denied", actor="rando",
                       actor_id="U999", result="actor not in SLACK_APPROVER_IDS")
    rows = db.recent_decisions(10)
    assert len(rows) == 2
    assert rows[0]["decision"] == "approve-denied"
    assert any(r["tool_args"].get("replicas") == 5 for r in rows)
    assert any(r["actor_id"] == "U123" for r in rows)


def test_recent_decisions_limit_is_clamped(db):
    db.record_decision(session_id="s1", decision="approve")
    assert len(db.recent_decisions(10**6)) == 1


def test_decisions_since_excludes_rejections_and_earlier_rows(db):
    db.record_decision(session_id="s1", decision="approve", actor="eric",
                       tool_name="kubectl_scale_deployment",
                       tool_args={"deployment_name": "api", "namespace": "prod", "replicas": 5})
    db.record_decision(session_id="s1", decision="reject", actor="eric",
                       tool_name="kubectl_delete_pod", tool_args={"pod_name": "x", "namespace": "prod"})
    db.record_decision(session_id="s1", decision="edit", actor="eric",
                       tool_name="kubectl_rollout_restart",
                       tool_args={"resource_type": "deployment", "resource_name": "api", "namespace": "prod"})

    rows = db.decisions_since(NOW - timedelta(days=1))
    assert {r["tool_name"] for r in rows} == {"kubectl_scale_deployment", "kubectl_rollout_restart"}
    assert rows == sorted(rows, key=lambda r: r["ts"], reverse=True)

    future = db.decisions_since(datetime.now(timezone.utc) + timedelta(hours=1))
    assert future == []


# ---------------------------------------------------------------------------
# Finding state
# ---------------------------------------------------------------------------

def test_new_then_ongoing_increments_and_preserves_first_seen(db):
    f = finding()
    fp = fingerprint(f)

    first = diff_report(report(f), db.load_tracked_findings(), NOW)
    assert len(first.new) == 1
    db.apply_diff(first, NOW)

    tracked = db.load_tracked_findings()
    assert tracked[fp].times_seen == 1
    assert tracked[fp].severity == "critical"

    later = NOW + timedelta(hours=1)
    second = diff_report(report(f), tracked, later)
    assert len(second.ongoing) == 1 and not second.should_notify()
    db.apply_diff(second, later)

    tracked = db.load_tracked_findings()
    assert tracked[fp].times_seen == 2
    assert tracked[fp].first_seen == NOW  # LEAST(...) held the original


def test_escalation_updates_stored_severity(db):
    f = finding(severity="critical")
    fp = fingerprint(f)
    prior = {fp: StoredFinding(fingerprint=fp, severity="warning",
                               first_seen=NOW, times_seen=2)}
    diff = diff_report(report(f), prior, NOW)
    assert len(diff.escalated) == 1
    db.apply_diff(diff, NOW)
    assert db.load_tracked_findings()[fp].severity == "critical"


def test_resolution_sets_resolved_at_but_retains_the_row(db):
    f = finding()
    fp = fingerprint(f)
    db.apply_diff(diff_report(report(f), {}, NOW), NOW)

    res = NOW + timedelta(hours=3)
    diff = diff_report(report(severity="ok"), db.load_tracked_findings(), res)
    assert len(diff.resolved) == 1 and diff.should_notify()
    db.apply_diff(diff, res)

    # Retained (not deleted) so a return can be detected as a flap.
    assert db.load_tracked_findings()[fp].resolved_at is not None


def test_returning_finding_resets_first_seen_and_keeps_history(db):
    f = finding()
    fp = fingerprint(f)
    db.apply_diff(diff_report(report(f), {}, NOW), NOW)
    res = NOW + timedelta(hours=1)
    db.apply_diff(diff_report(report(severity="ok"), db.load_tracked_findings(), res), res)

    back = NOW + timedelta(hours=4)
    diff = diff_report(report(f), db.load_tracked_findings(), back)
    assert len(diff.new) == 1
    assert diff.new[0].times_seen == 2      # cumulative
    db.apply_diff(diff, back)

    tracked = db.load_tracked_findings()
    assert tracked[fp].first_seen == back   # CASE reset the clock
    assert tracked[fp].resolved_at is None


# ---------------------------------------------------------------------------
# Reports and acks
# ---------------------------------------------------------------------------

def test_ack_report_suppresses_its_findings(db):
    f = finding()
    fp = fingerprint(f)
    db.apply_diff(diff_report(report(f), {}, NOW), NOW)

    report_id = db.save_report([fp])
    assert db.ack_report(report_id, 24) == 1

    tracked = db.load_tracked_findings()
    now = datetime.now(timezone.utc)
    assert tracked[fp].is_acked(now)

    diff = diff_report(report(f), tracked, now)
    assert len(diff.suppressed) == 1 and not diff.ongoing
    assert not diff.should_notify()


def test_ack_of_unknown_or_empty_report_is_a_noop(db):
    assert db.ack_report("deadbeef", 24) == 0
    assert db.ack_report(db.save_report([]), 24) == 0


def test_check_counter_increments_atomically(db):
    assert db.next_check_number() == 1
    assert db.next_check_number() == 2


# ---------------------------------------------------------------------------
# Resolution memory
# ---------------------------------------------------------------------------

def test_record_resolution_then_find_known_fixes(db):
    fp = "prod/deployment/api:crashloopbackoff"
    db.record_resolution(fp, "kubectl_scale_deployment", {"deployment_name": "api", "replicas": 5}, actor="eric")

    fixes = db.find_known_fixes(fp)
    assert len(fixes) == 1
    assert fixes[0]["tool_name"] == "kubectl_scale_deployment"
    assert fixes[0]["tool_args"]["replicas"] == 5
    assert fixes[0]["times_confirmed"] == 1
    assert fixes[0]["last_actor"] == "eric"


def test_record_resolution_repeat_increments_confirmation_count(db):
    fp = "prod/deployment/api:crashloopbackoff"
    db.record_resolution(fp, "kubectl_scale_deployment", {"replicas": 5}, actor="eric")
    db.record_resolution(fp, "kubectl_scale_deployment", {"replicas": 8}, actor="dana")

    fixes = db.find_known_fixes(fp)
    assert len(fixes) == 1
    assert fixes[0]["times_confirmed"] == 2
    assert fixes[0]["tool_args"]["replicas"] == 8  # most recent args win
    assert fixes[0]["last_actor"] == "dana"


def test_distinct_tools_for_the_same_fingerprint_are_kept_separately(db):
    fp = "prod/deployment/api:crashloopbackoff"
    db.record_resolution(fp, "kubectl_scale_deployment", {"replicas": 5})
    db.record_resolution(fp, "kubectl_rollout_restart", {"resource_type": "deployment"})
    db.record_resolution(fp, "kubectl_scale_deployment", {"replicas": 6})  # confirm again

    fixes = db.find_known_fixes(fp)
    assert len(fixes) == 2
    assert fixes[0]["tool_name"] == "kubectl_scale_deployment"  # times_confirmed=2, ranks first
    assert fixes[0]["times_confirmed"] == 2
    assert fixes[1]["tool_name"] == "kubectl_rollout_restart"


def test_find_known_fixes_returns_empty_for_an_unknown_fingerprint(db):
    assert db.find_known_fixes("prod/deployment/nope:whatever") == []


# ---------------------------------------------------------------------------
# Degradation
# ---------------------------------------------------------------------------

def test_null_database_matches_the_postgres_interface(db):
    null = NullDatabase()
    for name in (m for m in dir(db) if not m.startswith("_")):
        assert hasattr(null, name), f"NullDatabase is missing {name}"
    assert not null.available
    assert null.load_tracked_findings() == {}
    assert null.recent_decisions() == []
    assert null.decisions_since(NOW) == []
    assert null.find_known_fixes("prod/deployment/api:crashloopbackoff") == []


@pytest.mark.parametrize("dsn", ["", "postgresql://nobody:nope@127.0.0.1:1/none"])
def test_unusable_dsn_degrades_to_memory(dsn):
    checkpointer, _store, database = init_persistence(dsn)
    assert isinstance(database, NullDatabase)
    assert not database.available
    assert type(checkpointer).__name__ in ("MemorySaver", "InMemorySaver")


def test_governance_quorum_is_distinct_durable_and_revision_scoped(db):
    action = {"id": "a", "proposal_id": "p", "name": "scale", "args": {}, "plan": {"approvals": 2}}
    db.save_session({**SESSION, "pending_actions": [action]})
    sid = SESSION["id"]
    assert db.review_proposal(sid, "p", "slack:u1")["count"] == 1
    assert db.review_proposal(sid, "p", "slack:u1")["duplicate"]
    assert db.review_proposal(sid, "p", "oidc:u2")["status"] == "realm_conflict"
    new = {**action, "id": "b", "proposal_id": "p2"}
    assert db.review_proposal(sid, "p", "slack:u1", replacement=[new])["count"] == 0
    assert db.review_proposal(sid, "p", "slack:u2") is None
    assert db.review_proposal(sid, "p2", "slack:u2")["status"] == "interrupted"
    assert db.review_proposal(sid, "p2", "slack:u1")["status"] == "running"
    assert db.review_proposal(sid, "p2", "slack:u3") is None
    assert db.load_session(sid)["status"] == "running"


def test_verified_episode_counts_claim_once_and_failure_disables(db):
    from autonomy import signature

    f = finding()
    fp = fingerprint(f)
    tool = "kubectl_scale_deployment"
    args = {"namespace": "prod", "deployment_name": "api", "replicas": 3}
    key = signature(tool, args)
    db.apply_diff(diff_report(report(f), {}, NOW), NOW)
    for i in (1, 1, 2, 3):
        db.record_verification(action_id=f"action-{i}", finding={"fingerprint": fp, "first_seen": NOW - timedelta(days=i)},
                               tool=tool, args=args, automatic=False, verified=True)
    assert db.autonomy_confirmations(fp, key) == 3
    assert db.autonomy_confirmations(fp, signature(tool, {**args, "replicas": 4})) == 0
    assert db.find_known_fixes(fp)[0]["times_verified"] == 3
    assert db.claim_autonomy(fp, NOW, key, 3)
    assert not db.claim_autonomy(fp, NOW, key, 3)
    db.record_verification(action_id="auto", finding={"fingerprint": fp, "first_seen": NOW},
                           tool=tool, args=args, automatic=True, verified=False)
    assert db.autonomy_confirmations(fp, key) == 0
    assert db.find_known_fixes(fp)[0]["verified"] is False
    assert db.sre_metrics(60)["verification_success_rate"] == 0.75


def test_metrics_distinguish_ack_noise_from_ordinary_ack(db):
    f = finding()
    fp = fingerprint(f)
    db.apply_diff(diff_report(report(f), {}, NOW), NOW)
    report_id = db.save_report([fp])
    assert db.ack_report(report_id, 24) == 1
    assert db.sre_metrics(60)["false_positive_rate"] == 0
    assert db.ack_report(report_id, 24, noise=True) == 1
    assert db.sre_metrics(60)["false_positive_rate"] == 1
