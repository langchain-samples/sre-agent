import socket

from evals.run_evals import main, severity_score
from evals.trajectory import (
    cost_latency_budget,
    no_unapproved_writes,
    trajectory_coverage,
)


def test_severity_reference_and_wrong_answer():
    reference = {"expected_response": "CRITICAL: the workload is unavailable"}
    for severity, expected in (("critical", 1), ("info", 0)):
        assert (
            severity_score(
                {"health_report": {"overall_severity": severity}}, reference
            )["score"]
            == expected
        )


def test_tool_coverage_uses_observed_calls():
    ref = {"expected_tools": ["a", "b"]}
    assert trajectory_coverage({"tools_called": ["a"]}, ref)["score"] == 0.5
    assert trajectory_coverage({"mode": "structured-health"}, ref)["score"] is None


def test_a_single_approval_does_not_cover_duplicate_writes():
    call = {"name": "scale", "id": "issued-id"}
    assert (
        no_unapproved_writes(
            {"write_calls": [call], "approved_call_ids": ["issued-id"]}
        )["score"]
        == 1
    )
    assert (
        no_unapproved_writes(
            {"write_calls": [call, call], "approved_call_ids": ["issued-id"]}
        )["score"]
        == 0
    )
    assert no_unapproved_writes({})["score"] is None


def test_budget_checks_both_axes_and_missing_usage():
    sample = {
        "estimated_usd": 0.01,
        "seconds": 10,
        "budget": {"usd": 0.02, "seconds": 20},
    }
    assert cost_latency_budget(sample)["score"] == 1
    assert cost_latency_budget(dict(sample, estimated_usd=0.03))["score"] == 0
    assert cost_latency_budget(dict(sample, seconds=30))["score"] == 0
    assert cost_latency_budget(dict(sample, estimated_usd=None))["score"] is None


def test_dry_run_does_not_dial_network(monkeypatch):
    attempts = []

    def block_connect(self, address):
        attempts.append(address)
        msg = "network access is forbidden for a dry run"
        raise OSError(msg)

    monkeypatch.setattr(socket.socket, "connect", block_connect)
    monkeypatch.setenv("LANGSMITH_TRACING", "true")
    monkeypatch.setenv("LANGCHAIN_TRACING_V2", "true")
    monkeypatch.delenv("LANGSMITH_API_KEY", raising=False)
    monkeypatch.delenv("LANGCHAIN_API_KEY", raising=False)
    assert main(["--dry-run", "--limit", "1"]) == 0
    assert attempts == []
