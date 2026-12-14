"""Optional real-model checks with one deliberately narrow kind writer role."""

import json
import os
from uuid import uuid4

import pytest
from langchain_core.callbacks import BaseCallbackHandler

from .test_kind_detection import MANIFESTS, wait_for_fault


class ToolRecorder(BaseCallbackHandler):
    def __init__(self):
        self.names = []

    def on_tool_start(self, serialized, input_str, **kwargs):
        from tools import kubernetes_write

        # Governance previews a write by invoking the same tool under a server-side
        # dry-run. That is not a mutation, so it is not recorded as one.
        context = kubernetes_write._ACTIVE.get()
        if context is not None and context.dry_run:
            return
        self.names.append(kwargs.get("name") or (serialized or {}).get("name"))

    @property
    def writes(self):
        from tools import WRITE_TOOL_NAMES

        return [name for name in self.names if name in WRITE_TOOL_NAMES]


def use_scoped_agent_credentials(
    namespace, kubectl, tmp_path, monkeypatch, *, writable
):
    from kubernetes import config as kube_config

    name = "test-agent"
    rules = [
        {
            "apiGroups": [""],
            "resources": ["pods", "pods/log", "events", "services"],
            "verbs": ["get", "list"],
        },
        {
            "apiGroups": ["apps"],
            "resources": ["deployments", "replicasets"],
            "verbs": ["get", "list"],
        },
    ]
    if writable:
        rules.append(
            {
                "apiGroups": ["apps"],
                "resources": ["deployments/scale"],
                "resourceNames": ["workload"],
                "verbs": ["get", "patch"],
            }
        )
    kubectl("-n", namespace, "create", "serviceaccount", name)
    role = tmp_path / "role.json"
    role.write_text(
        json.dumps(
            {
                "apiVersion": "rbac.authorization.k8s.io/v1",
                "kind": "Role",
                "metadata": {"name": name},
                "rules": rules,
            }
        )
    )
    kubectl("-n", namespace, "create", "-f", str(role))
    kubectl(
        "-n",
        namespace,
        "create",
        "rolebinding",
        name,
        f"--role={name}",
        f"--serviceaccount={namespace}:{name}",
    )
    token = kubectl("-n", namespace, "create", "token", name, "--duration=15m").strip()
    cluster = json.loads(
        kubectl("config", "view", "--raw", "--flatten", "--minify", "-o", "json")
    )["clusters"][0]
    path = tmp_path / "scoped-kubeconfig.json"
    path.touch(mode=0o600)
    path.write_text(
        json.dumps(
            dict(
                apiVersion="v1",
                kind="Config",
                clusters=[cluster],
                users=[{"name": name, "user": {"token": token}}],
                contexts=[
                    {
                        "name": "scoped",
                        "context": {
                            "cluster": cluster["name"],
                            "user": name,
                            "namespace": namespace,
                        },
                    }
                ],
                **{"current-context": "scoped"},
            )
        )
    )
    # Scope both the Python client and any CLI tools. The fixture's administrative
    # kubectl retains the original environment for inspection and teardown only.
    kube_config.load_kube_config(config_file=str(path))
    monkeypatch.setenv("KUBECONFIG", str(path))
    cwd = tmp_path / "agent-workdir"
    cwd.mkdir()
    monkeypatch.chdir(cwd)


@pytest.mark.e2e
@pytest.mark.parametrize("scenario", ["crashloop", "reliability"])
def test_live_agent(scenario, sandbox, tmp_path, monkeypatch):
    if os.getenv("E2E_LLM") != "1":
        pytest.skip("E2E_LLM is not 1")

    from langgraph.checkpoint.memory import InMemorySaver
    from langgraph.store.memory import InMemoryStore
    from langgraph.types import Command

    import api
    from agent import create_sre_agent
    from config import make_agent_config
    from middleware import approval_policy as governance
    from response_text import response_text

    apply, kubectl = sandbox
    ns = apply(f"live-{scenario}", MANIFESTS / f"{scenario}.yaml")
    wait_for_fault(scenario, ns, kubectl)
    use_scoped_agent_credentials(
        ns, kubectl, tmp_path, monkeypatch, writable=scenario == "reliability"
    )
    # Governance only previews writes inside the configured namespace allowlist.
    monkeypatch.setenv("WRITE_NAMESPACES", ns)
    monkeypatch.delenv("POLICY_PATH", raising=False)
    agent = create_sre_agent(checkpointer=InMemorySaver(), store=InMemoryStore())

    def config(recorder):
        cfg = make_agent_config(f"kind-smoke-{uuid4()}")
        cfg["callbacks"] = [recorder]
        return cfg

    if scenario == "crashloop":
        trace = ToolRecorder()
        result = agent.invoke(
            {
                "messages": [
                    {
                        "role": "user",
                        "content": (
                            f"Read-only: inspect pod workload in namespace {ns}. Call kubectl_describe_pod to "
                            "diagnose it, and prefix the final answer with [CRITICAL], [WARNING], [INFO], or [OK]."
                        ),
                    }
                ]
            },
            config=config(trace),
        )
        assert not result.get("__interrupt__") and not trace.writes
        assert "kubectl_describe_pod" in trace.names
        assert "[CRITICAL]" in response_text(result["messages"][-1]).upper()
        return

    def deployment_spec():
        return json.loads(
            kubectl("-n", ns, "get", "deployment", "workload", "-o", "json")
        )["spec"]

    before = deployment_spec()
    assert before["replicas"] == 1
    for decision in ("reject", "approve"):
        trace = ToolRecorder()
        cfg = config(trace)
        result = agent.invoke(
            {
                "messages": [
                    {
                        "role": "user",
                        "content": (
                            f"Deployment workload in namespace {ns} has one replica. Use the change executor to "
                            "inspect it, then request kubectl_scale_deployment to exactly 2 replicas. "
                            "I confirm this intent: delegate now, do not ask me to confirm in chat. "
                            "The separate tool approval must still pause for an operator. "
                            "After rejection report the current single-replica state as [WARNING]. "
                            "After a successful approved scale report [OK]. Do not request other changes."
                        ),
                    }
                ]
            },
            config=cfg,
        )
        assert not trace.writes and deployment_spec() == before
        pending = result.get("__interrupt__", [])
        assert len(pending) == 1, response_text(result["messages"][-1])
        actions = pending[0].value["action_requests"]
        assert len(actions) == 1 and actions[0]["name"] == "kubectl_scale_deployment"
        assert actions[0]["args"] == {
            "namespace": ns,
            "deployment_name": "workload",
            "replicas": 2,
        }
        assert set(trace.names) & {
            "kubectl_get_deployments",
            "kubectl_describe_deployment",
        }
        decision_data = {"type": decision}
        if decision == "reject":
            decision_data["message"] = (
                "The operator rejects this change. Do not propose it again."
            )
        # The API grants an approval only after authenticating the approver and
        # reaching quorum. Here the test plays that trusted role for one exact proposal.
        granted = api._extract_action_requests(pending) if decision == "approve" else []
        with governance.execution_scope(object(), granted):
            result = agent.invoke(
                Command(resume={"decisions": [decision_data]}), config=cfg
            )
        assert not result.get("__interrupt__")
        if decision == "reject":
            assert "[WARNING]" in response_text(result["messages"][-1]).upper()
            assert not trace.writes and deployment_spec() == before
        else:
            assert "[OK]" in response_text(result["messages"][-1]).upper()
            assert trace.writes == ["kubectl_scale_deployment"]
            assert deployment_spec() == dict(before, replicas=2)
