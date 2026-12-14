from __future__ import annotations

import asyncio
import importlib.util
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import jwt
import pytest
import yaml
from cryptography.hazmat.primitives.asymmetric import rsa
from fastapi.testclient import TestClient
from langchain.agents import create_agent
from langchain_core.language_models.fake_chat_models import FakeMessagesListChatModel
from langchain_core.messages import AIMessage
from langgraph.checkpoint.memory import InMemorySaver
from langgraph.types import Command

import api
import audit_export
import auth
import autonomy
import verification
from middleware import approval_policy as gov
from policy import Policy, PolicyDenied, evaluate
from tools import kubernetes_write as writes

SCALE = "kubectl_scale_deployment"
ARGS = {"deployment_name": "web", "namespace": "test", "replicas": 3}


def test_reader_writer_no_wildcard_or_secret_rbac():
    root = Path(__file__).resolve().parents[1] / "k8s"
    for filename in root.glob("*.yaml"):
        for doc in yaml.safe_load_all(filename.read_text()):
            if doc and doc.get("kind") in {"Role", "ClusterRole"}:
                for rule in doc["rules"]:
                    for key in ("resources", "apiGroups", "verbs"):
                        assert not any("*" in value for value in rule[key])
                    assert "secrets" not in rule["resources"]
    base = yaml.safe_load((root / "kustomization.yaml").read_text())
    assert not any("writer" in resource or "cordon" in resource for resource in base["resources"])
    spec = importlib.util.spec_from_file_location("writer_rbac", root / "render-writer-rbac.py")
    renderer = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(renderer)
    docs = list(renderer.render("test,staging,test"))
    assert [(d["kind"], d["metadata"]["namespace"]) for d in docs] == [
        ("Role", "staging"), ("RoleBinding", "staging"), ("Role", "test"), ("RoleBinding", "test"),
    ]
    assert all(d["roleRef"]["kind"] == "Role" for d in docs if d["kind"] == "RoleBinding")
    with pytest.raises(ValueError):
        list(renderer.render("kube-system"))


@pytest.mark.parametrize("route", ["approve", "reject", "edit", "audit"])
def test_web_hitl_unauthenticated_is_401(route, monkeypatch):
    monkeypatch.delenv("API_APPROVER_TOKENS", raising=False)
    client = TestClient(api.app)
    if route == "audit":
        response = client.get("/api/audit")
    else:
        response = client.post(f"/api/{route}", json={"session_id": "s", "args": {}})
    assert response.status_code == 401
    assert response.headers["WWW-Authenticate"] == "Bearer"


def test_api_uses_static_bearer_identity(monkeypatch):
    monkeypatch.setenv("API_APPROVER_TOKENS", '{"t":"alice"}')
    session = api.Session(id="s", thread_id="t", status=api.SessionStatus.INTERRUPTED)
    monkeypatch.setattr(api, "_get_session", lambda _: session)
    review = Mock(return_value={"status": "interrupted", "count": 1, "required": 2})
    monkeypatch.setattr(api, "_review", review)
    audit = Mock()
    monkeypatch.setattr(api, "_audit", audit)
    response = TestClient(api.app).post("/api/approve", json={"session_id": "s", "proposal_id": "p"},
                                        headers={"Authorization": "Bearer t"})
    assert response.status_code == 200 and response.json()["count"] == 1
    review.assert_called_once_with(session, "p", "alice")
    audit.assert_called_once_with(session, "approval-recorded", actor="alice", actor_id="alice")


def test_slack_default_deny_and_opt_in(monkeypatch, caplog):
    monkeypatch.delenv("ALLOW_ANY_SLACK_APPROVER", raising=False)
    assert not auth.slack_approver_allowed("U12", set())
    assert auth.slack_approver_allowed("U12", {"U12"})
    monkeypatch.setenv("ALLOW_ANY_SLACK_APPROVER", "true")
    assert auth.slack_approver_allowed("U12", set())
    assert not auth.slack_approver_allowed("", set())
    assert not auth.slack_approver_allowed("U99", {"U12"})
    auth.validate_auth_settings(set())
    assert "UNRESTRICTED SLACK APPROVALS" in caplog.text


def test_oidc_signature_and_claims(monkeypatch):
    private = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    issuer = "https://issuer.example"
    monkeypatch.setenv("OIDC_ISSUER", issuer)
    monkeypatch.setenv("OIDC_AUDIENCE", "sre-approval")
    monkeypatch.setattr(auth, "_jwks_client", lambda *_: SimpleNamespace(
        get_signing_key=lambda _: SimpleNamespace(key=private.public_key(), algorithm_name="RS256")))
    claims = {"sub": "alice", "exp": datetime.now(timezone.utc) + timedelta(minutes=5), "iss": issuer, "aud": "sre-approval"}
    def token(claims, key=private):
        return "Bearer " + jwt.encode(claims, key, algorithm="RS256", headers={"kid": "k"})
    assert auth.require_approver(token(claims)) == "oidc:alice"
    for wrong in ({"aud": "other"}, {"iss": "https://other.example"}, {"exp": 0}):
        with pytest.raises(api.HTTPException) as error:
            auth.require_approver(token({**claims, **wrong}))
        assert error.value.status_code == 401
    with pytest.raises(api.HTTPException):
        auth.require_approver(token(claims, rsa.generate_private_key(public_exponent=65537, key_size=2048)))


def test_policy_scope_tiers_freeze_budget_and_per_tool(monkeypatch):
    monkeypatch.setenv("WRITE_NAMESPACES", "test,kube-system,prod")
    policy = Policy.model_validate({"namespaces": {"test": "dev"}, "auto_tiers": ["dev"],
                                    "freezes": [{"start": "2026-01-01T00:00:00Z", "end": "2026-01-02T00:00:00Z",
                                                 "namespaces": ["test"]}]})
    assert evaluate(policy, SCALE, {**ARGS, "namespace": "prod"}).approvals == 2
    assert evaluate(policy, SCALE, ARGS, now=datetime(2026, 1, 5, tzinfo=timezone.utc)).auto
    with pytest.raises(PolicyDenied, match="freeze"):
        evaluate(policy, SCALE, ARGS, now=datetime(2026, 1, 1, tzinfo=timezone.utc))
    with pytest.raises(PolicyDenied, match="protected"):
        evaluate(policy, SCALE, {**ARGS, "namespace": "kube-system"})
    with pytest.raises(PolicyDenied, match="WRITE_NAMESPACES"):
        evaluate(policy, SCALE, {**ARGS, "namespace": "other"})
    with pytest.raises(PolicyDenied, match="replica delta"):
        evaluate(policy, SCALE, ARGS, [{"target": ["app"], "replicas_delta": 3}])
    with pytest.raises(PolicyDenied, match="blast-radius"):
        evaluate(policy, "kubectl_delete_pod", ARGS, [{"target": ["pod"], "deleted_pod": True, "deployment_owner": ["uid", 3]}])
    with pytest.raises(PolicyDenied, match="bulk target count"):
        evaluate(policy, "kubectl_scale_bulk", {"targets_json": json.dumps([ARGS] * 6)})
    with pytest.raises(PolicyDenied, match="disabled"):
        evaluate(Policy.model_validate({"tools": {SCALE: {"enabled": False}}}), SCALE, ARGS)


class FakeApps:
    def __init__(self):
        self.replicas = 1
        self.calls = []

    def read_namespaced_deployment_scale(self, name, namespace, **kwargs):
        from kubernetes.client import V1ObjectMeta, V1Scale, V1ScaleSpec
        return V1Scale(metadata=V1ObjectMeta(name=name, namespace=namespace, uid="uid", resource_version="10"),
                       spec=V1ScaleSpec(replicas=self.replicas))

    def patch_namespaced_deployment_scale(self, name, namespace, body, **kwargs):
        assert body["metadata"]["resourceVersion"] == "10"
        self.calls.append(kwargs.get("dry_run"))
        result = self.read_namespaced_deployment_scale(name, namespace)
        result.spec.replicas = body["spec"]["replicas"]
        if not kwargs.get("dry_run"):
            self.replicas = result.spec.replicas
        return result


@pytest.fixture
def apps(monkeypatch):
    app = FakeApps()
    monkeypatch.setenv("WRITE_NAMESPACES", "test")
    monkeypatch.delenv("POLICY_PATH", raising=False)
    monkeypatch.setattr(writes, "apps_v1", lambda: app)
    monkeypatch.setattr(verification, "observe", lambda *_: verification.Snapshot(False, {}, frozenset(), "uid", app.replicas))
    return app


def test_preview_and_cas_reject_drift(apps):
    plan = gov.prepare(SCALE, ARGS)
    assert apps.calls == ["All"] and apps.replicas == 1
    change = plan["changes"][0]
    assert '+    "replicas": 3' in change["diff"]
    assert change["rollback"]["args"]["replicas"] == 1
    apps.replicas = 2
    with pytest.raises(PolicyDenied, match="live state"):
        gov.execute_approved(SCALE, ARGS, plan, lambda: writes.kubectl_scale_deployment.invoke(ARGS))
    assert apps.calls == ["All", "All"] and apps.replicas == 2


class ToolModel(FakeMessagesListChatModel):
    def bind_tools(self, tools, **kwargs):
        return self


def _graph(args, *, middleware=None):
    model = ToolModel(responses=[AIMessage(content="", tool_calls=[{"name": SCALE, "args": args, "id": "call"}]),
                                 AIMessage(content="done")])
    return create_agent(model, [writes.kubectl_scale_deployment], middleware=[middleware or gov.ApprovalPolicyMiddleware()],
                        checkpointer=InMemorySaver())


def test_middleware_annotates_interrupt_and_executes_only_exact_grant(apps):
    graph = _graph(ARGS)
    config = {"configurable": {"thread_id": "graph"}}
    paused = graph.invoke({"messages": [{"role": "user", "content": "scale web"}]}, config=config)
    assert apps.calls == ["All"]
    [action] = api._extract_action_requests(paused["__interrupt__"])
    assert action["plan"]["approvals"] == 2
    assert "policy passed" in api._approval_description([action])
    with gov.execution_scope(object(), [action]):
        resumed = graph.invoke(Command(resume={"decisions": [{"type": "approve"}]}), config=config)
    assert resumed["messages"][-1].content == "done"
    assert apps.calls == ["All", "All", None] and apps.replicas == 3


def test_middleware_denies_out_of_scope_before_interrupt_and_write(apps):
    graph = _graph({**ARGS, "namespace": "elsewhere"})
    result = graph.invoke({"messages": [{"role": "user", "content": "scale web"}]},
                          config={"configurable": {"thread_id": "deny"}})
    assert not result.get("__interrupt__")
    error = next(m for m in result["messages"] if "WRITE_NAMESPACES" in m.content)
    assert error.tool_call_id == "call"
    assert any(isinstance(m, AIMessage) and m.tool_calls and m.tool_calls[0]["id"] == "call" for m in result["messages"])
    assert apps.calls == []


def test_graph_resume_without_trusted_grant_does_not_write(apps):
    graph = _graph(ARGS)
    config = {"configurable": {"thread_id": "untrusted"}}
    graph.invoke({"messages": [{"role": "user", "content": "scale web"}]}, config=config)
    result = graph.invoke(Command(resume={"decisions": [{"type": "approve"}]}), config=config)
    assert any("no exact proposal" in m.content for m in result["messages"])
    assert apps.calls == ["All"]


def test_verification_requires_ready_owner_and_original_signal(monkeypatch):
    baseline = verification.Snapshot(False, {"old": 4}, frozenset({"oomkilled"}), "deploy", 1)
    samples = iter([
        verification.Snapshot(True, {"new": 1}, frozenset({"oomkilled"}), "deploy", 2),
        verification.Snapshot(True, {"new": 1}, frozenset(), "deploy", 2),
        verification.Snapshot(True, {"new": 1}, frozenset(), "deploy", 2),
    ])
    monkeypatch.setattr(verification, "observe", lambda *_: next(samples))
    params = dict(finding={"reason": "OOMKilled"}, expected_replicas=2, window_seconds=0.5, interval_seconds=0.001)
    assert asyncio.run(verification.watch("test", "web", baseline, **params))[0]
    monkeypatch.setattr(verification, "observe", lambda *_: baseline)
    assert not asyncio.run(verification.watch("test", "web", baseline, **{**params, "window_seconds": 0.02}))[0]
    monkeypatch.setattr(verification, "observe", lambda *_: verification.Snapshot(
        True, {"new": 0}, frozenset({"imagepullbackoff"}), "deploy", 2,
    ))
    assert not asyncio.run(verification.watch("test", "web", baseline, **{**params, "window_seconds": 0.02}))[0]


def test_earned_autonomy_requires_exact_verified_threshold_and_tier(apps, monkeypatch):
    monkeypatch.setenv("AUTONOMY_MODE", "auto")
    changes = gov.prepare(SCALE, ARGS)["changes"]
    finding = {"fingerprint": "test/deployment/web:notready"}
    db = Mock(available=True)
    db.autonomy_confirmations.return_value = 2
    auto_policy = Policy.model_validate({"namespaces": {"test": "dev"}, "auto_tiers": ["dev"]})
    verdict = evaluate(auto_policy, SCALE, ARGS, changes)
    assert not autonomy.eligible(db, verdict, SCALE, ARGS, finding, changes)
    db.autonomy_confirmations.return_value = 3
    assert autonomy.eligible(db, verdict, SCALE, ARGS, finding, changes)
    db.autonomy_confirmations.assert_called_with(finding["fingerprint"], autonomy.signature(SCALE, ARGS))
    assert not autonomy.eligible(db, evaluate(Policy(), SCALE, ARGS), SCALE, ARGS, finding, changes)


def test_audit_export_failure_is_counted_without_raising(monkeypatch):
    exporter = audit_export.AuditExporter()
    monkeypatch.setenv("AUDIT_WEBHOOK_URL", "https://audit.example/v1")
    sender = Mock()
    sender.post.side_effect = OSError("offline")
    client = Mock()
    client.__enter__ = Mock(return_value=sender)
    client.__exit__ = Mock(return_value=False)
    monkeypatch.setattr(audit_export.httpx, "Client", lambda **_: client)
    exporter.start()
    try:
        exporter.send({"decision": "approve"})
        exporter._queue.join()
        assert exporter.failed == 1
        assert sender.post.call_args.kwargs["content"] == '{"decision":"approve"}\n'
    finally:
        exporter.stop()


def test_registry_covers_every_exported_write_and_future_tools():
    from tools import WRITE_TOOLS

    middleware = gov.ApprovalPolicyMiddleware(gated_tools=[*WRITE_TOOLS, "new_mutator"])
    assert {tool.name for tool in WRITE_TOOLS} | {"new_mutator"} <= middleware.gated_tool_names()
    for tool in WRITE_TOOLS:
        assert middleware.interrupt_on[tool.name]["allowed_decisions"] == ["approve", "edit", "reject"]
    assert middleware._requires_gate("unknown_non_read_tool")
    assert not middleware._requires_gate("kubectl_get_pods")


def test_staged_edit_executes_only_freshly_reviewed_arguments(apps):
    graph = _graph(ARGS)
    config = {"configurable": {"thread_id": "edit"}}
    paused = graph.invoke({"messages": [{"role": "user", "content": "scale web"}]}, config=config)
    [old] = api._extract_action_requests(paused["__interrupt__"])
    new_args = {**ARGS, "replicas": 2}
    edited = {**old, "args": new_args, "plan": gov.prepare(SCALE, new_args), "edited": True}
    scenario = api.Session(id="s", thread_id="t", pending_actions=[edited])
    with gov.execution_scope(scenario, [edited]):
        graph.invoke(api._resume_decisions(scenario), config=config)
    assert apps.replicas == 2


def test_automatic_graph_run_uses_claim_and_calls_watch_hook(apps, monkeypatch, tmp_path):
    policy = tmp_path / "policy.yaml"
    policy.write_text("namespaces: {test: dev}\nauto_tiers: [dev]\n")
    monkeypatch.setenv("POLICY_PATH", str(policy))
    monkeypatch.setenv("AUTONOMY_MODE", "auto")
    db = Mock(available=True)
    db.verification_findings.return_value = [{"fingerprint": "test/deployment/web:notready", "first_seen": "now", "reason": "NotReady"}]
    db.autonomy_confirmations.return_value = 3
    db.claim_autonomy.return_value = True
    callback = Mock()
    monkeypatch.setattr(gov, "_db", db)
    monkeypatch.setattr(gov, "_auto_enabled", True)
    monkeypatch.setattr(gov, "_on_executed", callback)
    with gov.execution_scope(SimpleNamespace(auto_authorized=True)):
        result = _graph(ARGS).invoke({"messages": [{"role": "user", "content": "scale web"}]},
                                     config={"configurable": {"thread_id": "auto"}})
    assert not result.get("__interrupt__")
    assert apps.calls == ["All", "All", None]
    db.claim_autonomy.assert_called_once()
    callback.assert_called_once()
    assert callback.call_args.args[-3:-1] == (True, True)


@pytest.mark.parametrize("name", ["declare_incident", "incident_page", "incident_timeline"])
def test_explicit_non_kubernetes_write_interrupts_and_reject_never_executes(name):
    from langchain_core.tools import StructuredTool

    execution = Mock(return_value="executed")

    def operation(note: str) -> str:
        """Execute an incident operation."""
        return execution(note)

    tool = StructuredTool.from_function(operation, name=name)
    model = ToolModel(responses=[AIMessage(content="", tool_calls=[{"name": name, "args": {"note": "test"}, "id": "call"}]),
                                 AIMessage(content="done")])
    graph = create_agent(model, [tool], middleware=[gov.ApprovalPolicyMiddleware(plain_hitl_tools={name: {"description": "Incident action"}})],
                         checkpointer=InMemorySaver())
    config = {"configurable": {"thread_id": "plain"}}
    result = graph.invoke({"messages": [{"role": "user", "content": "test"}]}, config=config)
    [action] = api._extract_action_requests(result["__interrupt__"])
    assert action["plan"]["plain"] and not action["plan"]["auto"]
    assert result["__interrupt__"][0].value["review_configs"][0]["allowed_decisions"] == ["approve", "reject"]
    graph.invoke(Command(resume={"decisions": [{"type": "reject"}]}), config=config)
    execution.assert_not_called()


def test_pod_delete_preview_sets_dry_run_in_body(monkeypatch):
    from kubernetes.client import V1ObjectMeta, V1Pod, V1PodStatus

    class Core:
        def read_namespaced_pod(self, *args, **kwargs):
            return V1Pod(metadata=V1ObjectMeta(name="web-pod", namespace="test", uid="p", resource_version="1"),
                         status=V1PodStatus())

        def delete_namespaced_pod(self, name, namespace, *, body, dry_run, **kwargs):
            assert dry_run == "All" and body.dry_run == ["All"]
            assert body.preconditions.uid == "p" and body.preconditions.resource_version == "1"

    monkeypatch.setattr(writes, "core_v1", Core)
    [change] = writes.preview_write(writes.kubectl_delete_pod, {"pod_name": "web-pod", "namespace": "test"})
    assert change["target"] == ["delete", "pod", "test", "web-pod"]


def test_same_arguments_without_matching_review_key_do_not_execute(apps):
    graph = _graph(ARGS)
    config = {"configurable": {"thread_id": "wrong-proposal"}}
    result = graph.invoke({"messages": [{"role": "user", "content": "test"}]}, config=config)
    [action] = api._extract_action_requests(result["__interrupt__"])
    with gov.execution_scope(object(), [{**action, "review_key": "different-proposal"}]):
        result = graph.invoke(Command(resume={"decisions": [{"type": "approve"}]}), config=config)
    assert any("no exact proposal" in m.content for m in result["messages"])
    assert apps.calls == ["All"]
