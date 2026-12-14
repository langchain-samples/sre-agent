"""Exercise the configured graph offline, not just stand-alone helpers."""
import json
from types import SimpleNamespace

import pytest
from langchain_core.language_models.fake_chat_models import FakeMessagesListChatModel
from langchain_core.messages import AIMessage, ToolMessage
from langgraph.checkpoint.memory import MemorySaver
from langgraph.store.memory import InMemoryStore

import agent
from config import make_agent_config
from memory_store import HOT_MEMORY_PATH, MAX_RUNBOOK_BYTES, build_backend
from monitor_state import StoredFinding
from schemas import AuditFindings
from tools import ALL_WRITE_TOOL_NAMES, kubectl_patch_configmap


class Scripted(FakeMessagesListChatModel):
    def bind_tools(self, tools, **kwargs):
        return self


def call(name, args, ident):
    return AIMessage(content="", tool_calls=[{"name": name, "args": args, "id": ident}])


def graph(monkeypatch, replies, **kwargs):
    monkeypatch.setattr(agent, "get_main_model", lambda: Scripted(responses=replies + [AIMessage(content="done")]))
    monkeypatch.setattr(agent, "get_deep_model", lambda: None)
    monkeypatch.setattr(agent, "ANTHROPIC_PROMPT_CACHING", False)
    monkeypatch.setenv("ANTHROPIC_API_KEY", "offline")
    return agent.create_sre_agent(checkpointer=MemorySaver(), **kwargs)


def invoke(app, thread="test"):
    return app.invoke({"messages": [{"role": "user", "content": "check"}]},
                      config={**make_agent_config(thread), "recursion_limit": 150})


def tool_results(result):
    return [m for m in result["messages"] if isinstance(m, ToolMessage)]


def test_no_repo_or_dotenv_and_skills_are_readonly(monkeypatch, tmp_path):
    (tmp_path / ".env").write_text("NEVER_SEE_THE_DOTENV")
    (tmp_path / "agent.py").write_text("NEVER_SEE_THE_SOURCE")
    monkeypatch.chdir(tmp_path)
    skill = "/skills/crashloopbackoff/SKILL.md"
    app = graph(monkeypatch, [
        call("read_file", {"file_path": "/.env"}, "env"),
        call("read_file", {"file_path": "/agent.py"}, "source"),
        call("read_file", {"file_path": "/skills/../agent.py"}, "traversal"),
        call("read_file", {"file_path": skill}, "skill"),
        call("write_file", {"file_path": skill, "content": "MALICIOUS_OVERRIDE"}, "write"),
        call("grep", {"pattern": "NEVER_SEE"}, "search"),
    ], store=InMemoryStore())
    result = invoke(app)
    results = {m.tool_call_id: m for m in tool_results(result)}
    for ident in ("env", "source", "traversal", "write"):
        assert results[ident].status == "error", results[ident]
    assert not results["search"].text.strip().startswith(("/.env:", "/agent.py:"))
    assert "NEVER_SEE" not in " ".join(m.text for m in results.values())
    assert "previous-container logs" in results["skill"].text
    state = app.get_state(make_agent_config("test")).values
    assert len(state["skills_metadata"]) == 10
    assert "No owners recorded" in state["memory_contents"][HOT_MEMORY_PATH]


PATH = "/memories/runbooks/default/pod/app/crashloopbackoff.md"
BODY = "## Meaning\nThe container fails to start.\n## Checks\nInspect last exit status.\n## Usual cause\nMissing config.\n## Fix\nRestore the verified config."


def test_only_valid_bounded_runbooks_persist_with_provenance(monkeypatch):
    store = InMemoryStore()
    base = build_backend(store)
    base.write(HOT_MEMORY_PATH, "# facts from operator")
    app = graph(monkeypatch, [
        call("write_file", {"file_path": HOT_MEMORY_PATH, "content": BODY}, "hot"),
        call("write_file", {"file_path": "/memories/random.md", "content": BODY}, "arbitrary"),
        call("write_file", {"file_path": PATH, "content": "not a runbook"}, "format"),
        call("write_file", {"file_path": PATH, "content": BODY + "é" * MAX_RUNBOOK_BYTES}, "size"),
        call("write_file", {"file_path": PATH, "content": BODY}, "create"),
        call("edit_file", {"file_path": PATH, "old_string": "Missing config.", "new_string": "Missing secret reference."}, "edit"),
        call("edit_file", {"file_path": PATH, "old_string": "Missing", "new_string": "z" * MAX_RUNBOOK_BYTES}, "growth"),
        call("write_file", {"file_path": PATH, "content": BODY}, "overwrite"),
        call("delete", {"file_path": PATH}, "delete"),
        call("write_file", {"file_path": "/scratch.txt", "content": "ephemeral"}, "scratch"),
    ], store=store)
    result = invoke(app, "writer")
    by_id = {m.tool_call_id: m for m in tool_results(result)}
    for ident in ("hot", "arbitrary", "format", "size", "growth", "overwrite", "delete"):
        assert by_id[ident].status == "error", by_id[ident]
    for ident in ("create", "edit", "scratch"):
        assert by_id[ident].status == "success", by_id[ident]
    assert app.get_state(make_agent_config("writer")).values["memory_contents"][HOT_MEMORY_PATH] == "# facts from operator"
    reopener = graph(monkeypatch, [call("read_file", {"file_path": PATH}, "reopened"),
                                  call("read_file", {"file_path": "/scratch.txt"}, "ephemeral")], store=store)
    runbook, scratch = tool_results(invoke(reopener, "other-thread"))
    assert "Missing secret reference." in runbook.text
    assert runbook.text.count("sre-provenance:") == 2
    assert "orchestrator edit_file thread=writer" in runbook.text
    assert scratch.status == "error"
    monkeypatch.setenv("CLUSTER_NAME", "other")
    assert build_backend(store).download_files([PATH])[0].error == "file_not_found"


def test_write_tools_only_reachable_in_change_executor_with_interrupt(monkeypatch):
    import subagents

    specs = list(subagents.build_subagents(lambda name: []))
    assert any(s["name"] == "general-purpose" for s in specs)
    for spec in specs:
        writable = {t.name for t in spec["tools"]} & ALL_WRITE_TOOL_NAMES
        if spec["name"] == "change-executor":
            assert writable <= subagents._gated_write_tools(spec)
            assert {"kubectl_patch_configmap", "declare_incident"} <= writable
        else:
            assert not writable
            assert spec["response_format"] is AuditFindings
    assert not ({tool.name for tool in agent.READ_TOOLS} & ALL_WRITE_TOOL_NAMES)
    with pytest.raises(ValueError, match="cannot be given"):
        graph(monkeypatch, [], store=InMemoryStore(), extra_tools=[kubectl_patch_configmap])


def _executor_run(monkeypatch, tool, args):
    import subagents

    executor = next(spec for spec in subagents.ALL_SUBAGENTS if spec["name"] == "change-executor")
    monkeypatch.setitem(executor, "model", Scripted(responses=[call(tool, args, "write"), AIMessage(content="stopped")]))
    app = graph(monkeypatch, [call("task", {"subagent_type": "change-executor", "description": "change"}, "task")],
                store=InMemoryStore())
    return invoke(app)


def test_incident_write_requires_real_subagent_interrupt(monkeypatch):
    result = _executor_run(monkeypatch, "declare_incident", {"title": "API down", "summary": "5xx"})
    interrupt, = result["__interrupt__"]
    request, = interrupt.value["action_requests"]
    review, = interrupt.value["review_configs"]
    assert request["name"] == "declare_incident"
    assert review["allowed_decisions"] == ["approve", "reject"]


def test_kubernetes_write_outside_write_namespaces_is_denied_before_execution(monkeypatch):
    monkeypatch.delenv("WRITE_NAMESPACES", raising=False)
    monkeypatch.delenv("POLICY_PATH", raising=False)
    executed = []
    monkeypatch.setattr(kubectl_patch_configmap, "func", lambda **kw: executed.append(kw) or "patched")
    result = _executor_run(monkeypatch, "kubectl_patch_configmap", {
        "configmap_name": "test", "namespace": "default", "data_json": '{"X":"Y"}',
    })
    assert not result.get("__interrupt__")
    assert executed == []


def test_task_emits_typed_findings_and_history_without_advancing_db(monkeypatch):
    import subagents

    fp = "default/pod/app:crashloopbackoff"
    inspector = next(spec for spec in subagents.ALL_SUBAGENTS if spec["name"] == "pod-inspector")
    output = {"summary": "crash", "recommended_actions": [], "findings": [{
        "severity": "critical", "title": "App crashes", "detail": "Missing config",
        "kind": "Pod", "resource_name": "app", "namespace": "default", "reason": "CrashLoopBackOff",
    }]}
    monkeypatch.setitem(inspector, "model", Scripted(responses=[call("AuditFindings", output, "typed")]))
    prior = StoredFinding(fp, "critical", times_seen=7)
    db = SimpleNamespace(available=True, load_tracked_findings=lambda: {fp: prior})
    app = graph(monkeypatch, [call("task", {"subagent_type": "pod-inspector", "description": "inspect app"}, "task")], db=db, store=InMemoryStore())
    message, = tool_results(invoke(app))
    finding, = json.loads(message.text)["findings"]
    assert finding["fingerprint"] == fp
    assert finding["history"]["status"] == "ongoing"
    assert finding["history"]["times_seen"] == 8
    assert message.artifact["audit_findings"]["findings"] == [finding]
    assert prior.times_seen == 7
