"""Credentials are never needed for these service boundary tests."""

import asyncio
import importlib
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from langchain_anthropic import ChatAnthropic

from evals import evaluators
import llm
from middleware import tracing
from middleware.tool_search import AnthropicToolSearch
from subagents import build_subagents
from tools import HELM_READ_TOOLS, WRITE_TOOL_NAMES, kubectl_get_pods
from tools.resolution_memory import make_resolution_memory_tool


def test_resolution_memory_only_suggests_persistence_after_verification():
    record = {"tool_name": "kubectl_rollout_restart", "times_confirmed": 3,
              "tool_args": {"secret": "do not replay me"}}
    db = SimpleNamespace(find_known_fixes=lambda _: [record])
    lookup = make_resolution_memory_tool(db)
    args = {"namespace": "web", "kind": "Pod", "resource_name": "frontend", "reason": "CrashLoopBackOff"}
    prior = lookup.invoke(args)
    path = "/memories/runbooks/web/pod/frontend/crashloopbackoff.md"
    assert "not independently verified" in prior and path in prior
    assert "update" not in prior
    record["times_verified"] = 2
    verified = lookup.invoke(args)
    assert "independently verified 2x" in verified and f"update `{path}`" in verified
    assert "do not replay me" not in verified


def test_deep_model_opt_in(monkeypatch):
    monkeypatch.setattr(llm, "LLM_PROVIDER", "anthropic")
    monkeypatch.delenv("ANTHROPIC_DEEP_MODEL", raising=False)
    assert llm.get_deep_model() is None
    monkeypatch.setenv("ANTHROPIC_DEEP_MODEL", "claude-opus-4-6")
    deep_model = llm.get_deep_model()
    assert deep_model == "anthropic:claude-opus-4-6"
    deep = next(s for s in build_subagents(lambda name: [], deep_model=deep_model) if s["name"] == "deep-investigator")
    assert deep["model"] == deep_model
    assert not {t.name for t in deep["tools"]} & WRITE_TOOL_NAMES.keys()
    monkeypatch.setattr(llm, "LLM_PROVIDER", "openai")
    monkeypatch.setenv("OPENAI_DEEP_MODEL", "provider-test-deep-model")
    monkeypatch.setenv("OPENAI_API_KEY", "offline")
    assert llm.get_deep_model().model_name == "provider-test-deep-model"


def test_anthropic_native_tool_search_defers_only_selected_reads():
    class Request(SimpleNamespace):
        def override(self, **changes):
            return Request(**{**vars(self), **changes})

    model = ChatAnthropic(model="claude-sonnet-4-6", api_key="offline")
    long_tail = HELM_READ_TOOLS[0]
    middleware = AnthropicToolSearch([long_tail.name])
    request = Request(model=model, tools=[kubectl_get_pods, long_tail])
    deferred = middleware.wrap_model_call(request, lambda req: req)
    actual = model.bind_tools(deferred.tools).kwargs["tools"]
    assert {tool["name"] for tool in actual} == {kubectl_get_pods.name, long_tail.name, "tool_search_tool_bm25"}
    assert "defer_loading" not in actual[0]
    assert actual[1]["defer_loading"] is True
    assert actual[-1]["type"] == "tool_search_tool_bm25_20251119"
    other = request.override(model=object())
    assert middleware.wrap_model_call(other, lambda req: req) is other


def test_trace_tags_and_feedback(monkeypatch):
    monkeypatch.setenv("CLUSTER_NAME", "kind-test")
    original = {"tags": ["retain"], "metadata": {"test": True}}
    labels = tracing.trace_config(original, trigger="alert", namespace="target", fingerprint="a/b/c:d")
    assert labels["tags"] == ["retain", "trigger:alert", "cluster:kind-test"]
    assert labels["metadata"] == {"test": True, "trigger": "alert", "cluster": "kind-test", "namespace": "target", "fingerprint": "a/b/c:d"}
    assert original["metadata"] == {"test": True}
    with tracing.trace_scope("scheduled"):
        from langsmith import get_tracing_context
        assert get_tracing_context()["metadata"]["trigger"] == "scheduled"

    client = Mock()
    monkeypatch.setattr(tracing, "Client", client)
    monkeypatch.setattr(tracing, "get_env_var", lambda _: None)
    tracing.record_hitl_feedback("run", "approve", "operator")
    client.assert_not_called()
    monkeypatch.setattr(tracing, "get_env_var", lambda _: "test-key")
    tracing.record_hitl_feedback("run", "reject", "operator")
    client.return_value.create_feedback.assert_called_once_with(
        "run", key="hitl_decision", score=0, value="reject", source_info={"actor": "operator"}
    )
    client.side_effect = RuntimeError("network")
    tracing.record_hitl_feedback("run", "approve", "operator")  # best effort


@pytest.mark.parametrize("reference", ["WARNING: fix soon", "[WARNING]\nfix soon", "**headline**\n## WARNING: fix soon"])
def test_eval_prefers_structured_and_accepts_legacy_reference(reference):
    actual = {"expected_response": "[CRITICAL] fallback", "structured_response": {"findings": [
        {"severity": "info"}, {"severity": "warning"},
    ]}}
    result = evaluators.severity_accuracy({"outputs": actual}, {"outputs": {"expected_response": reference}})
    assert result["severity_accuracy"] == 1


def test_evaluator_judge_is_lazy_and_uses_typed_content(monkeypatch):
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    monkeypatch.setattr(llm, "get_subagent_model", Mock(side_effect=RuntimeError("constructed at import")))
    module = importlib.reload(evaluators)
    llm.get_subagent_model.assert_not_called()

    class Judge:
        async def ainvoke(self, messages):
            assert '"overall_severity": "critical"' in messages[0]["content"]
            return module.QualityGrade(reasoning="matches", score=5, specific=True, actionable=True, correct_diagnosis=True)

    monkeypatch.setattr(module, "_judge", Judge)
    score = asyncio.run(module.response_quality(
        {"outputs": {"health_report": {"overall_severity": "critical"}}},
        {"outputs": {"expected_response": "CRITICAL: service down"}},
    ))
    assert score["response_quality"] == 1
