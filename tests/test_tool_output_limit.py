"""Large responses are searchable in thread scratch, with a byte backstop."""
from types import SimpleNamespace

from langgraph.store.memory import InMemoryStore

from middleware.tool_output import MAX_TOOL_OUTPUT_BYTES, cap_text
from test_agent_core import call, graph, invoke, tool_results
from tools import kubernetes_read


def test_100k_log_survives_and_is_offloaded(monkeypatch):
    log = "old diagnostic line\n" * 5100 + "NEWEST_LINE_STARTUP_FAILURE\n"
    assert 100_000 < len(log) < MAX_TOOL_OUTPUT_BYTES
    monkeypatch.setattr(kubernetes_read, "core_v1", lambda: SimpleNamespace(read_namespaced_pod_log=lambda **_: log))
    app = graph(monkeypatch, [
        call("kubectl_get_pod_logs", {"pod_name": "test", "tail_lines": 5101}, "logs"),
        call("grep", {"pattern": "NEWEST_LINE_STARTUP_FAILURE", "path": "/large_tool_results/", "output_mode": "content"}, "grep"),
    ], store=InMemoryStore())
    pointer, matches = tool_results(invoke(app))
    assert "/large_tool_results/" in pointer.text
    assert "TRUNCATED" not in pointer.text
    assert "NEWEST_LINE_STARTUP_FAILURE" in matches.text


def test_hard_byte_cap_keeps_newest_utf8_log_lines(monkeypatch):
    huge = "☃ " * MAX_TOOL_OUTPUT_BYTES + "\nNEWEST FAILURE\n"
    monkeypatch.setattr(kubernetes_read, "core_v1", lambda: SimpleNamespace(read_namespaced_pod_log=lambda **_: huge))
    capped = kubernetes_read.kubectl_get_pod_logs.invoke({"pod_name": "test"})
    assert len(capped.encode()) <= MAX_TOOL_OUTPUT_BYTES
    assert capped.startswith("[TRUNCATED:")
    assert capped.endswith("NEWEST FAILURE\n")
    assert "�" not in capped


def test_non_log_cap_keeps_front():
    capped = cap_text("first\n" + "x" * MAX_TOOL_OUTPUT_BYTES + "last", name="get_pods", tail=False)
    assert len(capped.encode()) <= MAX_TOOL_OUTPUT_BYTES
    assert capped.startswith("first\n") and "[TRUNCATED:" in capped
    assert cap_text("small", name="get_pods", tail=False) == "small"
