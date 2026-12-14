"""The CLI resumes a paused write with an exact, single-approval scope."""
import json
from types import SimpleNamespace

import main
from middleware import approval_policy as governance


def paused(approvals: int) -> dict:
    plan = {"changes": [{}], "approvals": approvals, "review_key": "k"}
    request = {"name": "kubectl_scale_deployment", "args": {"replicas": 2},
               "description": json.dumps(plan)}
    return {"__interrupt__": [SimpleNamespace(value={"action_requests": [request]})]}


class Agent:
    def invoke(self, command, config):
        self.decisions = command.resume["decisions"]
        self.grants = governance._grants.get()
        return {"messages": []}


def test_terminal_approval_authorizes_the_exact_proposal():
    agent = Agent()
    main.resume(agent, paused(1), {}, approve=True)
    assert agent.decisions == [{"type": "approve"}]
    assert [g["args"] for g in agent.grants] == [{"replicas": 2}]


def test_terminal_cannot_satisfy_a_quorum():
    agent = Agent()
    main.resume(agent, paused(2), {}, approve=True)
    assert agent.decisions[0]["type"] == "reject"
    assert agent.grants == ()


def test_rejection_carries_no_execution_scope():
    agent = Agent()
    main.resume(agent, paused(1), {}, approve=False, message="no")
    assert agent.decisions == [{"type": "reject", "message": "no"}]
    assert agent.grants == ()
