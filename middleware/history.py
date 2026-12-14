"""Forward typed specialist results to the orchestrator with read-only history."""
from __future__ import annotations

import json
import logging
from types import SimpleNamespace

from langchain.agents.middleware import AgentMiddleware
from langchain_core.messages import ToolMessage
from langgraph.types import Command
from pydantic import ValidationError

from monitor_state import fingerprint
from schemas import AuditFindings

log = logging.getLogger("sre-agent.history")


class FindingHistory(AgentMiddleware):
    def __init__(self, db=None):
        self.db = db

    def _annotate(self, request, result):
        call = request.tool_call
        if (call["name"] != "task" or call["args"].get("subagent_type") == "change-executor"
                or not isinstance(result, Command) or not isinstance(result.update, dict)):
            return result
        messages = result.update.get("messages")
        if not isinstance(messages, list):
            return result
        updated = [self._message(message, call["id"]) for message in messages]
        if all(new is old for old, new in zip(messages, updated)):
            return result
        return Command(graph=result.graph, goto=result.goto, resume=result.resume,
                       update={**result.update, "messages": updated})

    def _message(self, message, call_id):
        if not isinstance(message, ToolMessage) or message.tool_call_id != call_id:
            return message
        try:
            report = AuditFindings.model_validate_json(message.text)
        except ValidationError:
            return message  # tool errors/refusals are ordinary text
        history = {}
        if getattr(self.db, "available", False) and report.findings:
            from scheduler import annotate_with_history

            try:
                diff = annotate_with_history(SimpleNamespace(findings=report.findings), self.db)
                # A scoped specialist's absence of evidence never resolves a cluster finding.
                history = {item.fingerprint: {
                    "status": item.status, "times_seen": item.times_seen,
                    "first_seen": item.first_seen.isoformat(),
                    "acked": item in diff.suppressed,
                } for item in diff.active + diff.suppressed}
            except Exception:
                log.exception("Could not annotate specialist results with finding history")
        payload = report.model_dump(mode="json")
        for finding, row in zip(report.findings, payload["findings"]):
            fp = fingerprint(finding)
            row.update(fingerprint=fp)
            if fp in history:
                row.update(history=history[fp])
        artifact = message.artifact if isinstance(message.artifact, dict) else {}
        return message.model_copy(update={
            "content": json.dumps(payload),
            "artifact": {**artifact, "audit_findings": payload},
        })

    def wrap_tool_call(self, request, handler):
        return self._annotate(request, handler(request))

    async def awrap_tool_call(self, request, handler):
        return self._annotate(request, await handler(request))
