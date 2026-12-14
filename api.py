"""FastAPI server — SSE streaming, HITL endpoints, Slack Bolt, and monitoring scheduler."""
from __future__ import annotations
import asyncio
import json
import logging
import os
import re
import threading
import uuid
from pathlib import Path
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
from enum import Enum
from typing import Any, Optional

from dotenv import load_dotenv
from fastapi import Depends, FastAPI, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, HTMLResponse, PlainTextResponse
from langgraph.types import Command
from pydantic import BaseModel
from sse_starlette.sse import EventSourceResponse

from config import (
    CORS_ALLOW_ORIGINS,
    DATABASE_URL,
    MONITOR_ACK_HOURS,
    MONITORING_ENABLED,
    SLACK_APPROVER_IDS,
    make_agent_config,
)
from middleware.tracing import record_hitl_feedback, trace_scope
from integrations.webhooks import mount_alert_webhooks
from response_text import response_text
from auth import canonical_identity, require_approver, slack_approver_allowed, slack_unrestricted, validate_auth_settings
from audit_export import AuditExporter
import autonomy
import verification
from middleware import approval_policy as governance
from policy import load_policy


load_dotenv()

logging.basicConfig(level=logging.INFO)
log = logging.getLogger("sre-agent")

# A "health check / audit" request is served by the bounded, single-model-call
# structured path (scheduler.run_structured_health_check), NOT the full Deep
# Agents orchestrator — the orchestrator fans out to subagents and can blow past
# the langgraph recursion limit. Anything not matching this falls through to the
# agent as normal.
_HEALTH_CHECK_RE = re.compile(
    r"\b(health\s*[-]?\s*(check|audit|report|status)"
    r"|(cluster|cluster's)\s+health"
    r"|audit\s+(the\s+)?cluster"
    r"|(is|how'?s)\s+(the\s+)?cluster\s+(health|healthy|doing))\b",
    re.IGNORECASE,
)

# ---------------------------------------------------------------------------
# Session state
# ---------------------------------------------------------------------------

class SessionStatus(str, Enum):
    IDLE = "idle"
    RUNNING = "running"
    INTERRUPTED = "interrupted"
    DONE = "done"
    ERROR = "error"


@dataclass
class Session:
    id: str
    thread_id: str
    status: SessionStatus = SessionStatus.IDLE
    interrupt_data: Any = None
    pending_decisions: int = 1           # number of tool calls awaiting approval
    # Structured {"name": tool, "args": {...}} for each pending call. Kept
    # alongside interrupt_data (which is display-only stringified interrupts)
    # because the audit log has to record *what* was approved, not a repr.
    pending_actions: list = field(default_factory=list)
    last_response: str = ""
    source: str = "api"                  # 'api' | 'scheduler' | 'slack'
    slack_message_ts: Optional[str] = None
    slack_channel: Optional[str] = None  # channel to post responses back to
    slack_thread_ts: Optional[str] = None  # thread to reply in
    pending_hitl_actor: Optional[str] = None      # set on click, cleared on finalize
    pending_hitl_approved: Optional[bool] = None  # set on click, cleared on finalize
    auto_authorized: bool = False  # ephemeral; only set by authenticated Slack entrypoints
    last_run_id: Optional[str] = None  # ephemeral; the run that raised the pending interrupt
    event_queue: asyncio.Queue = field(default_factory=asyncio.Queue)

    def to_row(self) -> dict:
        """Durable fields only — event_queue is per-process and not persisted."""
        return {
            "id": self.id,
            "thread_id": self.thread_id,
            "status": self.status.value,
            "source": self.source,
            "pending_decisions": self.pending_decisions,
            "pending_actions": self.pending_actions,
            "interrupt_data": self.interrupt_data,
            "last_response": self.last_response,
            "slack_message_ts": self.slack_message_ts,
            "slack_channel": self.slack_channel,
            "slack_thread_ts": self.slack_thread_ts,
        }

    @classmethod
    def from_row(cls, row: dict) -> "Session":
        """Rebuild a session from Postgres with a fresh event queue."""
        return cls(
            id=row["id"],
            thread_id=row["thread_id"],
            status=SessionStatus(row["status"]),
            source=row.get("source") or "api",
            pending_decisions=row.get("pending_decisions") or 1,
            pending_actions=list(row.get("pending_actions") or []),
            interrupt_data=row.get("interrupt_data"),
            last_response=row.get("last_response") or "",
            slack_message_ts=row.get("slack_message_ts"),
            slack_channel=row.get("slack_channel"),
            slack_thread_ts=row.get("slack_thread_ts"),
        )


_sessions: dict[str, Session] = {}
_executor = ThreadPoolExecutor(max_workers=4)
_notifier = None   # set in lifespan
_agent = None      # set in lifespan
_scheduler = None  # set in lifespan
_db = None         # set in lifespan (persistence.PostgresDatabase | NullDatabase)
_main_loop = None
_verify_tasks = set()
_audit_export = AuditExporter()
on_decision = []  # integration callbacks: (session, decision, verified_actor_id)
on_decision.append(lambda session, decision, actor_id: record_hitl_feedback(
    session.last_run_id, decision, actor_id or "unknown"))


def _save(session: Session) -> None:
    """Write a session through to Postgres.

    Best-effort by design: losing durability is bad, but it must never take down
    an in-flight cluster diagnosis. Failures are logged and surfaced by /health.
    """
    if _db is None:
        return
    try:
        _db.save_session(session.to_row())
    except Exception:
        log.exception("Failed to persist session %s", session.id)


def _track(session: Session) -> Session:
    _sessions[session.id] = session
    _save(session)
    return session


def _recover_session(session_id: str) -> Optional[Session]:
    """Return a session from memory, falling back to Postgres.

    This is what makes a Slack Approve button survive a pod restart: the
    langgraph checkpoint still holds the interrupted graph under `thread_id`, so
    once the Session row is rehydrated the resume proceeds normally.
    """
    if session_id in _sessions:
        return _sessions[session_id]
    if _db is None:
        return None
    try:
        row = _db.load_session(session_id)
    except Exception:
        log.exception("Failed to load session %s", session_id)
        return None
    if not row:
        return None
    session = Session.from_row(row)
    _sessions[session_id] = session
    log.info(
        "Recovered session %s from Postgres (status=%s, pending=%d)",
        session.id, session.status, session.pending_decisions,
    )
    return session


def _get_session(session_id: str) -> Session:
    session = _recover_session(session_id)
    if session is None:
        raise HTTPException(404, f"Session '{session_id}' not found")
    return session


def _extract_action_requests(interrupts) -> list[dict]:
    actions = []
    proposal_id = uuid.uuid4().hex
    for interrupt in interrupts:
        val = interrupt.value if hasattr(interrupt, "value") else {}
        if not isinstance(val, dict):
            continue
        for req in val.get("action_requests", []) or []:
            if not isinstance(req, dict):
                continue
            try:
                plan = json.loads(req.get("description", ""))
                if not isinstance(plan, dict) or not (plan.get("changes") or plan.get("plain")) or not plan.get("approvals"):
                    plan = None
            except (ValueError, TypeError):
                plan = None
            actions.append({
                "id": uuid.uuid4().hex, "proposal_id": proposal_id,
                "review_key": (plan or {}).get("review_key"),
                "name": req.get("name") or req.get("action") or "",
                "args": req.get("args") or req.get("arguments") or {}, "plan": plan,
            })
    return actions


def _proposal(session):
    return (session.pending_actions[0].get("proposal_id") if session.pending_actions else None)


def _approval_description(actions):
    parts = []
    for action in actions:
        plan = action.get("plan")
        if not plan:
            return "No validated governance plan; start a new proposal."
        if plan.get("plain"):
            parts.append(f"{action['name']}: {plan['description']} (one human approval, no Kubernetes preview).\n"
                         + json.dumps(action["args"], sort_keys=True)[:1800])
            continue
        parts.append(f"{action['name']}: policy passed ({', '.join(plan['tiers'])}); "
                     f"{plan['approvals']} distinct approval(s) required.")
        if plan.get("suggest"):
            parts.append("Eligible for earned autonomy; this deployment is in suggest mode.")
        for c in plan["changes"]:
            verb, kind, ns, name = c["target"]
            parts.append(f"{verb} {kind} {ns}/{name}\nRollback: {c['rollback']['summary']}\n{c['diff']}")
    return "\n".join(parts)


def _audit(session: Session, decision: str, actor: str = "", actor_id: str = "",
           result: str = "", actions=None) -> None:
    """Append each decision, then enqueue its off-cluster metadata independently."""
    actions = actions if actions is not None else session.pending_actions
    for action in actions or [{}]:
        plan = action.get("plan") or {}
        metadata = {
            "proposal_id": action.get("proposal_id"), "action_id": action.get("id"),
            "fingerprint": (plan.get("finding") or {}).get("fingerprint"),
            "required_approvals": plan.get("approvals"),
            "rollback": [c["rollback"] for c in plan.get("changes", [])],
        }
        event = dict(session_id=session.id, thread_id=session.thread_id, decision=decision, actor=actor,
                     actor_id=actor_id, source=session.source, tool_name=action.get("name", ""), governance=metadata)
        try:
            if _db is not None:
                _db.record_decision(**event, tool_args=action.get("args") or {}, result=result)
        except Exception:
            log.exception("Failed to write HITL audit row (session=%s)", session.id)
        # Do not export raw tool arguments or rollback payloads (may contain configuration).
        _audit_export.send({**event, "ts": datetime.now(timezone.utc).isoformat(), "governance": {**metadata, "rollback": [r["summary"] for r in metadata["rollback"]]}})
    for callback in on_decision:
        try:
            callback(session, decision, actor_id)
        except Exception:
            log.exception("HITL decision callback failed")


def _review(session, proposal_id, actor, *, reject=False, replacement=None):
    if not _db or not _db.available:
        raise HTTPException(503, "Durable approval storage is required for writes")
    if session.status != SessionStatus.INTERRUPTED or not proposal_id or proposal_id != _proposal(session):
        raise HTTPException(409, "This approval card is not current; refresh the proposal")
    review = _db.review_proposal(session.id, proposal_id, actor, reject=reject, replacement=replacement)
    if review is None:
        raise HTTPException(409, "This proposal changed or is already resolved")
    if review["status"] == "realm_conflict":
        raise HTTPException(409, "This quorum must use the same identity provider or an administrator-configured identity mapping")
    if replacement:
        session.pending_actions = replacement
        session.interrupt_data = [_approval_description(replacement)]
    elif review["status"] == "running":
        session.status = SessionStatus.RUNNING
    return review


def _post_approval(session):
    if not _notifier or not _notifier.enabled or not _proposal(session):
        return
    proposal_id = _proposal(session)
    ts = _notifier.send_hitl_request(session.id, _approval_description(session.pending_actions),
                                   proposal_id=proposal_id, channel=session.slack_channel,
                                   thread_ts=session.slack_thread_ts)
    if ts and session.status == SessionStatus.INTERRUPTED and _proposal(session) == proposal_id:
        session.slack_message_ts = ts
        if _db:
            _db.attach_approval_message(session.id, proposal_id, ts)


def _approval_progress(session, review):
    if _notifier and session.slack_message_ts:
        _notifier.hitl_waiting(session.slack_message_ts, review["count"], review["required"],
                               channel=session.slack_channel, thread_ts=session.slack_thread_ts)


def _resume_decisions(session):
    decisions = []
    for action in session.pending_actions:
        decisions.append({"type": "edit", "edited_action": {"name": action["name"], "args": action["args"]}}
                         if action.get("edited") else {"type": "approve"})
    return Command(resume={"decisions": decisions})


def _approver_allowed(user_id: str) -> bool:
    return slack_approver_allowed(user_id, SLACK_APPROVER_IDS)


# ---------------------------------------------------------------------------
# Agent runner helpers (run in thread pool to avoid blocking event loop)
# ---------------------------------------------------------------------------

def _finalize_hitl_message(session: Session, result_text: str = ""):
    """If a HITL click was registered on this session, swap the 'processing' Slack
    message for the final verdict and clear the pending state."""
    if not (_notifier and session.slack_message_ts and session.pending_hitl_actor is not None):
        return
    _notifier.update_hitl_resolved(
        session.slack_message_ts,
        approved=bool(session.pending_hitl_approved),
        actor=session.pending_hitl_actor,
        result=result_text, channel=session.slack_channel,
    )
    session.pending_hitl_actor = None
    session.pending_hitl_approved = None
    session.slack_message_ts = None
    _save(session)


def _handle_result(result: dict, session: Session, loop):
    """Process an agent result — put events on the session queue and send Slack msgs."""
    # Resolve any in-flight HITL message before posting a new one
    _finalize_hitl_message(session)

    interrupts = result.get("__interrupt__", [])

    if interrupts:
        session.status = SessionStatus.INTERRUPTED
        session.pending_actions = _extract_action_requests(interrupts)
        session.interrupt_data = [_approval_description(session.pending_actions)]
        # Resume must send exactly one decision per pending tool call.
        session.pending_decisions = max(len(session.pending_actions), 1)

        # Persist before notifying: the Slack button must never point at a
        # session that was not written down.
        _save(session)

        _post_approval(session)

        asyncio.run_coroutine_threadsafe(
            session.event_queue.put({"type": "interrupt", "data": session.interrupt_data}),
            loop,
        )
    else:
        messages = result.get("messages", [])
        response = ""
        if messages:
            response = response_text(messages[-1])
        session.last_response = response
        session.status = SessionStatus.DONE
        session.pending_actions = []
        session.interrupt_data = None
        _save(session)

        # For scheduler-originated sessions, send Slack health report
        if session.source == "scheduler" and _notifier and _notifier.enabled:
            has_issues = any(
                kw in response.lower()
                for kw in ("critical", "crashloop", "oomkilled", "not ready", "evicted")
            )
            _notifier.send_health_report(response, has_issues=has_issues, source="scheduled")

        asyncio.run_coroutine_threadsafe(
            session.event_queue.put({"type": "done", "data": response}),
            loop,
        )
        todos = result.get("todos", [])
        if todos:
            asyncio.run_coroutine_threadsafe(
                session.event_queue.put({"type": "todos", "data": todos}),
                loop,
            )


def _invoke_scoped(agent, input_, config, session):
    resume = input_.resume if isinstance(input_, Command) else None
    approved = isinstance(resume, dict) and all(
        d.get("type") in {"approve", "edit"} for d in resume.get("decisions", [])
    )
    # A known root run ID lets a later approve/reject be attached as trace feedback.
    run_id = uuid.uuid4()
    session.last_run_id = str(run_id)
    with governance.execution_scope(session, session.pending_actions if approved else ()):
        return agent.invoke(input_, config={**config, "run_id": run_id})


def _run_direct_approval(session, loop):
    action = session.pending_actions[0]
    tool = governance.get_tool(action["name"])
    try:
        with governance.execution_scope(session):
            text = governance.execute_approved(action["name"], action["args"], action["plan"],
                                               lambda: tool.invoke(action["args"]), action_id=action["id"])
    except Exception:
        log.exception("Rollback execution refused or failed")
        text = "Rollback refused or failed; inspect current state and propose a fresh rollback."
    from langchain_core.messages import AIMessage
    _handle_result({"messages": [AIMessage(content=text)]}, session, loop)


def _offer_rollback(session, metadata):
    changes = metadata.get("changes", [])
    if len(changes) != 1 or any(a.get("direct") for a in session.pending_actions):
        return False
    rollback = changes[0]["rollback"]
    tool, args = rollback.get("tool"), rollback.get("args")
    if not tool:
        return False
    try:
        plan = governance.prepare(tool, args)
        # Restore only the exact state this action produced, not a later
        # operator/controller change or a replacement with the same name.
        if not changes[0].get("applied_hash") or changes[0]["applied_hash"] != plan["changes"][0]["before_hash"]:
            return False
        # Do not offer a no-op rollback if the original action did not change replicas.
        if tool == "kubectl_scale_deployment" and not plan["changes"][0]["replicas_delta"]:
            return False
    except Exception:
        log.warning("Rollback did not pass current policy and server dry-run")
        return False
    action = {"id": uuid.uuid4().hex, "proposal_id": uuid.uuid4().hex, "direct": True,
              "name": tool, "args": args, "plan": plan}
    rollback_session_id = f"rollback-{uuid.uuid4().hex}"
    rollback_session = _track(Session(id=rollback_session_id, thread_id=rollback_session_id,
                                      status=SessionStatus.INTERRUPTED, source="rollback",
                                      slack_channel=session.slack_channel, slack_thread_ts=session.slack_thread_ts,
                                      pending_actions=[action], interrupt_data=[_approval_description([action])]))
    _post_approval(rollback_session)
    return bool(rollback_session.slack_message_ts)


async def _verify_after(session, name, args, plan, automatic, succeeded, action_id):
    if automatic:
        action = {"id": action_id, "name": name, "args": args, "plan": plan}
        await asyncio.to_thread(_audit, session, "auto", "automation", "system:autonomy", actions=[action])
        if _notifier and _notifier.enabled:
            await asyncio.to_thread(_notifier.send_write_outcome, f"Automatic change {'applied' if succeeded else 'failed'}: {name}",
                                    channel=session.slack_channel, thread_ts=session.slack_thread_ts)
        if succeeded:
            await asyncio.to_thread(_offer_rollback, session, plan)
    if succeeded and plan["workload"] and plan["baseline"]:
        baseline = verification.Snapshot(**plan["baseline"])
        ok, reason = await verification.watch(*plan["workload"], baseline, finding=plan["finding"],
                                              expected_replicas=args.get("replicas"))
    else:
        ok, reason = False, ("no deterministic verification probe for this operation" if succeeded else
                             "write failed or did not complete")
    await asyncio.to_thread(_db.record_verification, action_id=action_id, finding=plan["finding"],
                            tool=name, args=args, automatic=automatic, verified=ok)
    if ok and plan["finding"]:
        for callback in verification.on_verified:
            try:
                await asyncio.to_thread(callback, plan["finding"]["fingerprint"], name, args)
            except Exception:
                log.exception("Verified resolution callback failed")
    if _notifier and _notifier.enabled:
        manual_plan = ""
        if not ok:
            manual_plan = " " + " ".join(c["rollback"]["summary"] for c in plan["changes"])
        await asyncio.to_thread(_notifier.send_write_outcome,
                                f"{name}: {'verified' if ok else 'not verified'} — {reason}.{manual_plan}",
                                channel=session.slack_channel, thread_ts=session.slack_thread_ts)
        if not ok and succeeded and not automatic:
            await asyncio.to_thread(_offer_rollback, session, plan)


def _schedule_verification(session, name, args, plan, automatic, succeeded, action_id):
    if not session or not _main_loop or not _db:
        return

    source = replace(session, slack_thread_ts=session.slack_thread_ts or session.slack_message_ts)

    def launch():
        job = asyncio.create_task(_verify_after(source, name, args, plan, automatic, succeeded, action_id))
        _verify_tasks.add(job)

        def finished(task):
            _verify_tasks.discard(task)
            if not task.cancelled() and task.exception():
                log.error("Verification watcher failed", exc_info=task.exception())

        job.add_done_callback(finished)

    _main_loop.call_soon_threadsafe(launch)


def _slack_review_error(body, client, actor_id, text):
    try:
        client.chat_postEphemeral(channel=body["channel"]["id"], user=actor_id, text=text)
    except Exception:
        log.exception("Could not acknowledge stale approval card")


def _run_agent_sync(agent, messages: list[dict], config: dict, session: Session, loop):
    try:
        result = _invoke_scoped(agent, {"messages": messages}, config, session)
        _handle_result(result, session, loop)
    except Exception as e:
        log.exception("Agent error (session=%s)", session.id)
        session.status = SessionStatus.ERROR
        _save(session)
        asyncio.run_coroutine_threadsafe(
            session.event_queue.put({"type": "error", "data": str(e)}), loop
        )


def _resume_agent_sync(agent, command: Command, config: dict, session: Session, loop):
    try:
        result = _invoke_scoped(agent, command, config, session)
        _handle_result(result, session, loop)
    except Exception as e:
        log.exception("Resume error (session=%s)", session.id)
        session.status = SessionStatus.ERROR
        _save(session)
        asyncio.run_coroutine_threadsafe(
            session.event_queue.put({"type": "error", "data": str(e)}), loop
        )


def _do_approve(session: Session, loop):
    """Approve a HITL interrupt — usable from both API handlers and Slack Bolt threads."""
    session.status = SessionStatus.RUNNING
    _save(session)
    session.event_queue = asyncio.Queue()
    if session.pending_actions and session.pending_actions[0].get("direct"):
        loop.run_in_executor(_executor, _run_direct_approval, session, loop)
        return
    config = make_agent_config(session.thread_id)
    loop.run_in_executor(
        _executor,
        _resume_agent_sync,
        _agent,
        _resume_decisions(session),
        config,
        session,
        loop,
    )


def _do_reject(session: Session, reason: str, loop):
    """Reject a HITL interrupt — usable from both API handlers and Slack Bolt threads."""
    session.status = SessionStatus.RUNNING
    _save(session)
    session.event_queue = asyncio.Queue()
    if session.pending_actions and session.pending_actions[0].get("direct"):
        _finalize_hitl_message(session, "Rollback rejected")
        session.status = SessionStatus.DONE
        session.pending_actions = []
        _save(session)
        return
    config = make_agent_config(session.thread_id)
    loop.run_in_executor(
        _executor,
        _resume_agent_sync,
        _agent,
        Command(resume={"decisions": [{"type": "reject", "message": reason}] * session.pending_decisions}),
        config,
        session,
        loop,
    )


# ---------------------------------------------------------------------------
# Slack chat helpers
# ---------------------------------------------------------------------------

_SLACK_MAX = 3000  # Slack text block character limit


def _post_long_response(client, channel: str, thread_ts: str, thinking_ts: str, response: str):
    """Post a response to Slack, handling long content gracefully.

    - Under 3000 chars: update the thinking message in place.
    - Over 3000 chars: update thinking message with a summary line, then upload
      the full content as a file snippet so nothing gets cut off.
    """
    if len(response) <= _SLACK_MAX:
        client.chat_update(channel=channel, ts=thinking_ts, text=response)
        return

    # First line of the response as a short summary
    summary = response.splitlines()[0][:200]
    client.chat_update(
        channel=channel,
        ts=thinking_ts,
        text=f"{summary}\n\n_Full output uploaded as a file below._",
    )
    client.files_upload_v2(
        channel=channel,
        thread_ts=thread_ts,
        content=response,
        filename="sre-agent-response.txt",
        title="Full Response",
    )


def _post_agent_result_to_slack(result: dict, session: Session, client, channel: str,
                                  thread_ts: str, thinking_ts: str):
    """Process agent result and update the Slack thinking message with the response."""
    interrupts = result.get("__interrupt__", [])
    if interrupts:
        session.status = SessionStatus.INTERRUPTED
        session.slack_channel = channel
        session.slack_thread_ts = thread_ts
        session.pending_actions = _extract_action_requests(interrupts)
        session.interrupt_data = [_approval_description(session.pending_actions)]
        session.pending_decisions = max(len(session.pending_actions), 1)
        _save(session)

        _post_approval(session)

        alerts_channel = os.getenv("SLACK_CHANNEL", "#sre-alerts")
        client.chat_update(
            channel=channel,
            ts=thinking_ts,
            text=f":warning: Action requires your approval — check {alerts_channel}",
        )
    else:
        messages = result.get("messages", [])
        response = ""
        if messages:
            response = response_text(messages[-1])
        session.last_response = response
        session.status = SessionStatus.DONE
        session.pending_actions = []
        session.interrupt_data = None
        _save(session)
        _post_long_response(client, channel, thread_ts, thinking_ts, response or "(no response)")


def _run_for_slack(text: str, session: Session, client, channel: str, thread_ts: str):
    """Run the agent for a Slack message and post the result back to the thread."""
    if not _agent:
        return
    thinking = client.chat_postMessage(
        channel=channel,
        thread_ts=thread_ts,
        text=":hourglass_flowing_sand: Working on it...",
    )
    try:
        config = make_agent_config(session.thread_id, trigger="mention")
        result = _invoke_scoped(_agent, {"messages": [{"role": "user", "content": text}]}, config, session)
        _post_agent_result_to_slack(result, session, client, channel, thread_ts, thinking["ts"])
    except Exception as e:
        session.status = SessionStatus.ERROR
        _save(session)
        log.exception("Slack agent error (session=%s)", session.id)
        client.chat_update(channel=channel, ts=thinking["ts"], text=f":red_circle: Error: {e}")


def _run_structured_health_check_for_slack(text: str, session: Session, client, channel: str, thread_ts: str):
    """Serve a health-check mention via the bounded single-model path (no orchestrator).

    This performs a fixed number of steps (zero-token collection + one structured
    model call) so it can never hit the recursion limit that the full agent does.
    """
    thinking = client.chat_postMessage(
        channel=channel,
        thread_ts=thread_ts,
        text=":mag: Running a cluster health check...",
    )
    try:
        from scheduler import annotate_with_history, run_structured_health_check

        with trace_scope("mention"):
            report, data = run_structured_health_check()
        # Read-only diff: annotates each finding with age / occurrence count
        # without advancing the counters, which stay owned by the scheduler so
        # ad-hoc requests cannot inflate them. Skipped entirely without a
        # database, since with no history every finding would be labelled NEW
        # on every run, which is worse than showing no label at all.
        diff = (
            annotate_with_history(report, _db)
            if (_db is not None and _db.available) else None
        )
        log.info(
            "Slack health check complete (session=%s, severity=%s, findings=%d, %s)",
            session.id, report.overall_severity, len(report.findings),
            diff.summary_line() if diff else "no history",
        )
        if _notifier and _notifier.enabled:
            _notifier.send_structured_report(
                report, source="slack", channel=channel, thread_ts=thread_ts,
                diff=diff,
            )
            # The structured report is posted as its own threaded message; drop the
            # transient placeholder (best-effort — ignore missing chat:write scope).
            try:
                client.chat_delete(channel=channel, ts=thinking["ts"])
            except Exception:
                client.chat_update(channel=channel, ts=thinking["ts"],
                                   text=":white_check_mark: Health check complete.")
        else:
            client.chat_update(channel=channel, ts=thinking["ts"],
                               text=report.summary or "(no findings)")
        session.last_response = report.summary
        session.status = SessionStatus.DONE
        _save(session)
    except Exception as e:
        session.status = SessionStatus.ERROR
        _save(session)
        log.exception("Slack health check error (session=%s)", session.id)
        client.chat_update(channel=channel, ts=thinking["ts"], text=f":red_circle: Error: {e}")


def _resume_for_slack(command, session: Session, client):
    """Resume a HITL-interrupted session and post the result back to the original thread."""
    if not _agent:
        return
    channel = session.slack_channel
    thread_ts = session.slack_thread_ts
    if not channel or not thread_ts:
        return
    thinking = client.chat_postMessage(
        channel=channel,
        thread_ts=thread_ts,
        text=":hourglass_flowing_sand: Continuing...",
    )
    try:
        config = make_agent_config(session.thread_id, trigger="mention")
        result = _invoke_scoped(_agent, command, config, session)
        _finalize_hitl_message(session)
        _post_agent_result_to_slack(result, session, client, channel, thread_ts, thinking["ts"])
    except Exception as e:
        session.status = SessionStatus.ERROR
        _save(session)
        log.exception("Slack resume error (session=%s)", session.id)
        _finalize_hitl_message(session, result_text=f"Error: {e}")
        client.chat_update(channel=channel, ts=thinking["ts"], text=f":red_circle: Error: {e}")


# ---------------------------------------------------------------------------
# Slack Bolt (Socket Mode — no public ingress required)
# ---------------------------------------------------------------------------

def _start_slack_bolt(main_loop: asyncio.AbstractEventLoop):
    """Start the Slack Bolt Socket Mode handler in a background thread."""
    bot_token = os.getenv("SLACK_BOT_TOKEN", "")
    app_token = os.getenv("SLACK_APP_TOKEN", "")
    if not bot_token or not app_token:
        log.info("SLACK_BOT_TOKEN or SLACK_APP_TOKEN not set — Slack Bolt not started")
        return

    try:
        from slack_bolt import App
        from slack_bolt.adapter.socket_mode import SocketModeHandler

        import re

        bolt = App(token=bot_token)

        @bolt.event("app_mention")
        def handle_mention(event, body, client):
            # Ignore Slack delivery retries — the first invocation is already in-flight
            if body.get("headers", {}).get("x-slack-retry-num"):
                return

            # Strip the @mention from the text
            text = re.sub(r"<@[A-Z0-9]+>", "", event.get("text", "")).strip()
            if not text:
                client.chat_postMessage(
                    channel=event["channel"],
                    thread_ts=event["ts"],
                    text="Hi! Ask me anything about your cluster — e.g. _grab logs from pod X_ or _run a health audit_.",
                )
                return

            channel = event["channel"]
            # Use the thread root as the thread_id so context is preserved per thread
            thread_ts = event.get("thread_ts") or event["ts"]
            session_id = f"slack-{thread_ts}"

            session = _recover_session(session_id)
            if session is None:
                session = _track(Session(
                    id=session_id,
                    thread_id=session_id,
                    source="slack",
                    slack_channel=channel,
                    slack_thread_ts=thread_ts,
                ))
            else:
                if session.status in (SessionStatus.RUNNING, SessionStatus.INTERRUPTED):
                    log.info("Ignoring duplicate Slack event for session %s (status=%s)", session_id, session.status)
                    return
                session.status = SessionStatus.RUNNING
                session.slack_channel = channel
                session.slack_thread_ts = thread_ts
                _save(session)

            session.auto_authorized = event.get("user") in SLACK_APPROVER_IDS
            log.info("Slack mention from %s: %s", event.get("user"), text[:80])
            # Submit to executor so this handler returns immediately (prevents Slack retries).
            # Health-check/audit requests use the bounded single-model path so they can
            # never hit the orchestrator's recursion limit; everything else goes to the agent.
            if _HEALTH_CHECK_RE.search(text):
                _executor.submit(_run_structured_health_check_for_slack, text, session, client, channel, thread_ts)
            else:
                _executor.submit(_run_for_slack, text, session, client, channel, thread_ts)

        def _resolve_click(body, client, verb: str):
            """Shared guard for approve/reject clicks.

            Returns ``(session, actor, actor_id)`` or None once it has already
            told the user why the click did nothing. Every rejection path
            replies — a silent return leaves someone believing they stopped a
            cluster change when they did not.
            """
            session_id, _, proposal_id = body["actions"][0]["value"].partition(":")
            user = body.get("user", {}) or {}
            actor = user.get("name") or "unknown"
            actor_id = user.get("id") or ""
            channel_id = (body.get("channel") or {}).get("id")

            def deny(text: str):
                try:
                    client.chat_postEphemeral(channel=channel_id, user=actor_id, text=text)
                except Exception:
                    log.exception("Failed to post ephemeral reply to %s", actor_id)

            if not _approver_allowed(actor_id):
                log.warning(
                    "Unauthorized %s attempt by %s (%s) on session %s",
                    verb, actor, actor_id, session_id,
                )
                deny(
                    f":no_entry: You are not authorised to {verb} cluster changes. "
                    "Approvals are restricted to the users in SLACK_APPROVER_IDS."
                )
                # Record the attempt — a denied approval is exactly the kind of
                # event an audit trail exists for.
                denied = _recover_session(session_id)
                if denied is not None:
                    _audit(
                        denied, f"{verb}-denied", actor=actor, actor_id=actor_id,
                        result="actor not in SLACK_APPROVER_IDS",
                    )
                return None

            session = _recover_session(session_id)
            if session is None:
                deny(
                    f":warning: Session `{session_id}` not found. It predates the current "
                    "database, or its record was removed."
                )
                return None
            if session.status != SessionStatus.INTERRUPTED:
                deny(
                    f":warning: Session `{session_id}` is not waiting for approval "
                    f"(status={session.status.value})."
                )
                return None
            return session, actor, actor_id, proposal_id

        @bolt.action("sre_approve")
        def handle_approve(ack, body, client):
            ack()
            resolved = _resolve_click(body, client, "approve")
            if resolved is None:
                return
            session, actor, actor_id, proposal_id = resolved
            log.info("Slack approve from %s for session %s", actor, session.id)
            try:
                verified_id = canonical_identity(f"slack:{actor_id}")
                review = _review(session, proposal_id, verified_id)
            except HTTPException as exc:
                _slack_review_error(body, client, actor_id, exc.detail)
                return
            if not review.get("duplicate"):
                _audit(session, "approve" if review["status"] == "running" else "approval-recorded",
                       actor=actor, actor_id=verified_id)
            if review["status"] != "running":
                _approval_progress(session, review)
                return

            if _notifier and session.slack_message_ts:
                _notifier.mark_hitl_processing(session.slack_message_ts, actor, "Approval", channel=session.slack_channel)
            session.pending_hitl_actor = actor
            session.pending_hitl_approved = True
            _save(session)

            if session.source == "slack":
                session.status = SessionStatus.RUNNING
                _save(session)
                _executor.submit(
                    _resume_for_slack,
                    _resume_decisions(session),
                    session,
                    client,
                )
            else:
                _do_approve(session, main_loop)

        @bolt.action("sre_reject")
        def handle_reject(ack, body, client):
            ack()
            resolved = _resolve_click(body, client, "reject")
            if resolved is None:
                return
            session, actor, actor_id, proposal_id = resolved
            log.info("Slack reject from %s for session %s", actor, session.id)
            try:
                verified_id = canonical_identity(f"slack:{actor_id}")
                _review(session, proposal_id, verified_id, reject=True)
            except HTTPException as exc:
                _slack_review_error(body, client, actor_id, exc.detail)
                return
            _audit(session, "reject", actor=actor, actor_id=verified_id)

            reason = ""
            if _notifier and session.slack_message_ts:
                _notifier.mark_hitl_processing(session.slack_message_ts, actor, "Rejection", channel=session.slack_channel)
            session.pending_hitl_actor = actor
            session.pending_hitl_approved = False
            _save(session)

            if session.source == "slack":
                session.status = SessionStatus.RUNNING
                _save(session)
                _executor.submit(
                    _resume_for_slack,
                    Command(resume={"decisions": [{"type": "reject", "message": reason}] * session.pending_decisions}),
                    session,
                    client,
                )
            else:
                _do_reject(session, reason, main_loop)

        @bolt.action(re.compile(r"^sre_ack(_noise)?$"))
        def handle_ack(ack, body, client):
            """Mute every finding in a monitoring report for MONITOR_ACK_HOURS.

            Not gated by SLACK_APPROVER_IDS: acking changes no cluster state, it
            only silences notifications, and an on-call engineer should be able
            to quiet a known issue without needing mutation rights.
            """
            ack()
            report_id = body["actions"][0]["value"]
            noise = body["actions"][0]["action_id"] == "sre_ack_noise"
            user = body.get("user", {}) or {}
            actor = user.get("name") or "unknown"
            channel_id = (body.get("channel") or {}).get("id")

            acked = 0
            if _db is not None:
                try:
                    acked = _db.ack_report(report_id, MONITOR_ACK_HOURS, noise=noise)
                except Exception:
                    log.exception("Ack failed (report=%s)", report_id)

            log.info("Slack ack from %s for report %s (%d findings)", actor, report_id, acked)
            if acked:
                client.chat_postMessage(
                    channel=channel_id,
                    thread_ts=(body.get("message") or {}).get("ts"),
                    text=(
                        f":mute: {actor} acked {acked} finding(s) for {MONITOR_ACK_HOURS}h — "
                        "they will stay tracked but will not re-alert until then."
                    ),
                )
            else:
                try:
                    client.chat_postEphemeral(
                        channel=channel_id,
                        user=user.get("id", ""),
                        text=(
                            ":warning: Nothing to ack — these findings were already "
                            "resolved, or this report predates the current database."
                        ),
                    )
                except Exception:
                    log.exception("Failed to post ephemeral ack reply")

        handler = SocketModeHandler(bolt, app_token)
        log.info("Starting Slack Bolt Socket Mode handler")
        handler.start()
    except Exception:
        log.exception("Slack Bolt failed to start")


# ---------------------------------------------------------------------------
# FastAPI app + lifespan
# ---------------------------------------------------------------------------

from contextlib import asynccontextmanager


@asynccontextmanager
async def lifespan(app: FastAPI):
    global _notifier, _agent, _scheduler, _db, _main_loop

    from llm import validate_provider_credentials
    validate_auth_settings(SLACK_APPROVER_IDS)
    validate_provider_credentials()
    load_policy()
    autonomy.mode()
    autonomy.minimum_confirmations()
    verification.verify_window()
    _main_loop = asyncio.get_running_loop()
    _audit_export.start()

    # 1. Durable state (Postgres, or in-memory fallback). Built first so the
    #    agent, session table, audit log, and scheduler all share one pool.
    from persistence import init_persistence
    checkpointer, store, _db = init_persistence(DATABASE_URL)

    # 2. Slack notifier
    from slack_notifier import make_notifier
    _notifier = make_notifier()
    governance.configure(db=_db, on_executed=_schedule_verification,
                         auto_enabled=bool(_db.available and _notifier.enabled and SLACK_APPROVER_IDS
                                           and os.getenv("SLACK_APP_TOKEN")))

    # 3. Slack tool
    from tools.slack import make_slack_notification_tool
    slack_tool = make_slack_notification_tool(_notifier)

    # 3b. Resolution-memory tool
    from tools.resolution_memory import make_resolution_memory_tool
    resolution_tool = make_resolution_memory_tool(_db)

    # 4. Agent (with Slack + resolution-memory tools injected)
    from agent import create_sre_agent
    _agent = create_sre_agent(
        extra_tools=[slack_tool, resolution_tool], checkpointer=checkpointer, store=store, db=_db
    )

    # 5. Slack Bolt Socket Mode in background thread
    main_loop = asyncio.get_event_loop()
    threading.Thread(target=_start_slack_bolt, args=(main_loop,), daemon=True).start()

    # 6. Monitoring scheduler. MONITORING_ENABLED is now actually honoured — it
    #    was previously documented and set in the manifest but read by no code,
    #    so scheduled checks ran regardless of the flag.
    from scheduler import MonitoringScheduler
    interval = int(os.getenv("MONITOR_INTERVAL_MINUTES", "30"))
    _scheduler = MonitoringScheduler(_agent, _notifier, interval_minutes=interval, db=_db)
    if MONITORING_ENABLED:
        await _scheduler.start()
    else:
        log.info("MONITORING_ENABLED is false — scheduled health checks not started")

    if _notifier.enabled:
        _notifier.send_alert("ok", "SRE Bot Started", "The autonomous SRE bot is online and monitoring the cluster.")

    if not _db.available:
        log.warning(
            "Running with NO durable state — pending HITL approvals will not survive a "
            "restart and no audit trail is being written. Set DATABASE_URL to fix."
        )

    log.info(
        "SRE Bot ready (scheduler=%dm, slack=%s, state=%s, approvers=%s)",
        interval, _notifier.enabled, _db.kind,
        f"{len(SLACK_APPROVER_IDS)} allowlisted" if SLACK_APPROVER_IDS else ("unrestricted" if slack_unrestricted() else "deny all"),
    )
    yield

    # Shutdown
    if _scheduler:
        await _scheduler.stop()
    governance.configure(db=None, on_executed=None)
    for job in list(_verify_tasks):
        job.cancel()
    await asyncio.gather(*_verify_tasks, return_exceptions=True)
    _audit_export.stop()
    if _db is not None:
        _db.close()
    log.info("SRE Bot shutdown")


app = FastAPI(title="SRE Bot", version="1.0.0", lifespan=lifespan)
mount_alert_webhooks(app, lambda: _agent, lambda: _notifier, lambda: _db)
# Empty by default. The bundled UI is same-origin so it needs no CORS grant, and
# a wildcard here let any page read /api/audit through an open port-forward.
# Read/chat routes remain unauthenticated; deploy behind your access proxy.
app.add_middleware(
    CORSMiddleware,
    allow_origins=CORS_ALLOW_ORIGINS,
    allow_methods=["*"],
    allow_headers=["*"],
)


# ---------------------------------------------------------------------------
# Request / Response models
# ---------------------------------------------------------------------------

class ChatRequest(BaseModel):
    message: str
    session_id: Optional[str] = None


class ApproveRequest(BaseModel):
    session_id: str
    proposal_id: str = ""


class RejectRequest(BaseModel):
    session_id: str
    proposal_id: str = ""
    reason: str = ""


class EditRequest(BaseModel):
    session_id: str
    proposal_id: str = ""
    args: dict[str, Any]


# ---------------------------------------------------------------------------
# Routes
# ---------------------------------------------------------------------------

@app.get("/health")
def health():
    # Deliberately still "ok" when Postgres is down: this is the liveness probe,
    # and crash-looping the bot because its database is unreachable would remove
    # the operator's ability to ask it what is wrong. `durable_state` is the
    # field to alert on — it makes the degradation visible instead of silent.
    return {
        "status": "ok",
        "in_cluster": os.path.exists("/var/run/secrets/kubernetes.io/serviceaccount/token"),
        "slack_enabled": _notifier.enabled if _notifier else False,
        "scheduler_running": _scheduler._running if _scheduler else False,
        "state_backend": _db.kind if _db else "uninitialized",
        "durable_state": _db.available if _db else False,
        "audit_export_failures": _audit_export.failed,
        "approvals_restricted": bool(SLACK_APPROVER_IDS) or not slack_unrestricted(),
    }


@app.get("/api/audit", dependencies=[Depends(require_approver)])
def audit_trail(limit: int = 50):
    """Recent HITL decisions — who approved or rejected which cluster change."""
    if _db is None or not _db.available:
        raise HTTPException(503, "No audit database configured (set DATABASE_URL)")
    rows = _db.recent_decisions(limit)
    return {
        "count": len(rows),
        "decisions": [
            {
                "ts": r["ts"].isoformat() if r.get("ts") else None,
                "session_id": r.get("session_id"),
                "actor": r.get("actor"),
                "actor_id": r.get("actor_id"),
                "decision": r.get("decision"),
                "source": r.get("source"),
                "tool_name": r.get("tool_name"),
                "tool_args": r.get("tool_args"),
                "result": r.get("result"),
                "governance": r.get("governance"),
            }
            for r in rows
        ],
    }


@app.post("/api/chat")
async def chat(req: ChatRequest):
    """Start or continue a conversation. Returns session_id for SSE streaming."""
    session = _recover_session(req.session_id) if req.session_id else None
    if session is None:
        session_id = str(uuid.uuid4())
        session = _track(Session(id=session_id, thread_id=session_id, source="api"))

    if session.status in (SessionStatus.RUNNING, SessionStatus.INTERRUPTED):
        raise HTTPException(409, "Session is running or awaiting approval")

    session.status = SessionStatus.RUNNING
    _save(session)
    session.event_queue = asyncio.Queue()
    loop = asyncio.get_event_loop()
    loop.run_in_executor(
        _executor,
        _run_agent_sync,
        _agent,
        [{"role": "user", "content": req.message}],
        make_agent_config(session.thread_id),
        session,
        loop,
    )
    return {"session_id": session.id, "status": "running"}


@app.get("/api/sessions/{session_id}/events")
async def stream_events(session_id: str):
    """SSE stream — yields done / interrupt / todos / error / heartbeat events."""
    session = _get_session(session_id)

    async def generator():
        while True:
            try:
                event = await asyncio.wait_for(session.event_queue.get(), timeout=60.0)
                yield json.dumps(event)
                if event["type"] in ("done", "error"):
                    break
                if event["type"] == "interrupt":
                    break
            except asyncio.TimeoutError:
                yield json.dumps({"type": "heartbeat"})

    return EventSourceResponse(generator())


@app.get("/api/sessions/{session_id}")
def get_session_status(session_id: str):
    s = _get_session(session_id)
    return {
        "session_id": s.id,
        "status": s.status,
        "source": s.source,
        "last_response": s.last_response,
        "interrupt_data": s.interrupt_data,
        "proposal_id": _proposal(s),
    }


@app.post("/api/approve")
async def approve(req: ApproveRequest, actor: str = Depends(require_approver)):
    session = _get_session(req.session_id)
    review = await asyncio.to_thread(_review, session, req.proposal_id, actor)
    if not review.get("duplicate"):
        _audit(session, "approve" if review["status"] == "running" else "approval-recorded", actor=actor, actor_id=actor)
    if review["status"] != "running":
        _approval_progress(session, review)
        return {"session_id": session.id, **review}
    if _notifier and session.slack_message_ts:
        _notifier.mark_hitl_processing(session.slack_message_ts, actor, "Approval", channel=session.slack_channel)
    session.pending_hitl_actor = actor
    session.pending_hitl_approved = True
    _do_approve(session, asyncio.get_running_loop())
    return {"session_id": session.id, **review}


@app.post("/api/reject")
async def reject(req: RejectRequest, actor: str = Depends(require_approver)):
    session = _get_session(req.session_id)
    await asyncio.to_thread(_review, session, req.proposal_id, actor, reject=True)
    if _notifier and session.slack_message_ts:
        _notifier.mark_hitl_processing(session.slack_message_ts, actor, "Rejection", channel=session.slack_channel)
    _audit(session, "reject", actor=actor, actor_id=actor, result=req.reason)
    session.pending_hitl_actor = actor
    session.pending_hitl_approved = False
    _do_reject(session, req.reason, asyncio.get_running_loop())
    return {"session_id": session.id, "status": "running"}


@app.post("/api/edit")
async def edit(req: EditRequest, actor: str = Depends(require_approver)):
    """Stage a fresh preview. Editing never grants approval or resumes the graph."""
    session = _get_session(req.session_id)
    if len(session.pending_actions) != 1 or session.pending_actions[0].get("direct"):
        raise HTTPException(409, "Only single agent-proposed actions can be edited")
    old = session.pending_actions[0]
    if (old.get("plan") or {}).get("plain"):
        raise HTTPException(409, "This approval type does not allow editing")
    try:
        plan = await asyncio.to_thread(governance.prepare, old["name"], req.args)
    except Exception as exc:
        raise HTTPException(422, "Edited arguments did not pass policy and server dry-run") from exc
    replacement = [{**old, "id": uuid.uuid4().hex, "proposal_id": uuid.uuid4().hex,
                    "edited": True, "args": req.args, "plan": plan}]
    review = await asyncio.to_thread(_review, session, req.proposal_id, actor, replacement=replacement)
    _audit(session, "edit-proposed", actor=actor, actor_id=actor)
    _post_approval(session)
    return {"session_id": session.id, "proposal_id": _proposal(session), **review}


@app.get("/api/metrics/sre", dependencies=[Depends(require_approver)])
def sre_metrics():
    return {"durable_state": bool(_db and _db.available), **(
        _db.sre_metrics(int(os.getenv("MONITOR_INTERVAL_MINUTES", "30"))) if _db else {}
    )}


@app.get("/metrics", response_class=PlainTextResponse)
def prometheus_metrics():
    stats = _db.sre_metrics(int(os.getenv("MONITOR_INTERVAL_MINUTES", "30"))) if _db else {}
    samples = [f"sre_audit_export_failures_total {_audit_export.failed}"]
    samples.extend(f"sre_{metric} {float(value)}" for metric, value in stats.items() if value is not None)
    return "\n".join(samples) + "\n"


@app.post("/api/trigger-check")
async def trigger_check():
    """Manually trigger an immediate health check outside the schedule."""
    if not _scheduler:
        raise HTTPException(503, "Scheduler not initialized")
    session_id = await _scheduler.trigger_now()
    return {"session_id": session_id, "status": "running"}


# ---------------------------------------------------------------------------
# Built-in web UI
# ---------------------------------------------------------------------------

@app.get("/assets/markdown-it.min.js", include_in_schema=False)
async def markdown_asset():
    return FileResponse(
        Path(__file__).parent / "static/vendor/markdown-it/markdown-it.umd.min.js",
        media_type="text/javascript",
    )


@app.get("/", response_class=HTMLResponse)
def ui():
    return HTMLResponse(content=_UI_HTML)


_UI_HTML = """<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>SRE Bot</title>
<style>
  * { box-sizing: border-box; margin: 0; padding: 0; }
  body { font-family: 'Segoe UI', sans-serif; background: #0f1117; color: #e2e8f0; height: 100vh; display: flex; flex-direction: column; }
  header { background: #1a1d2e; padding: 16px 24px; border-bottom: 1px solid #2d3748; display: flex; align-items: center; gap: 12px; }
  header h1 { font-size: 18px; font-weight: 600; color: #63b3ed; }
  .badge { background: #2d3748; color: #68d391; font-size: 11px; padding: 2px 8px; border-radius: 12px; }
  #chat { flex: 1; overflow-y: auto; padding: 24px; display: flex; flex-direction: column; gap: 16px; }
  .msg { max-width: 80%; padding: 12px 16px; border-radius: 12px; line-height: 1.6; white-space: pre-wrap; font-size: 14px; }
  .msg.user { align-self: flex-end; background: #2b6cb0; color: #fff; }
  .msg.bot { align-self: flex-start; background: #1a1d2e; border: 1px solid #2d3748; }
  .msg.markdown { white-space: normal; }
  .msg.bot p { margin: 0 0 10px; }
  .msg.bot p:last-child { margin-bottom: 0; }
  .msg.bot h1, .msg.bot h2, .msg.bot h3 { color: #f7fafc; line-height: 1.3; margin: 14px 0 8px; }
  .msg.bot h1 { font-size: 18px; } .msg.bot h2 { font-size: 16px; } .msg.bot h3 { font-size: 14px; }
  .msg.bot h1:first-child, .msg.bot h2:first-child, .msg.bot h3:first-child { margin-top: 0; }
  .msg.bot ul, .msg.bot ol { margin: 6px 0 10px 20px; }
  .msg.bot li { margin: 4px 0; }
  .msg.bot code { background: #2d3748; border-radius: 4px; padding: 1px 4px; color: #bee3f8; white-space: pre-wrap; }
  .msg.bot pre { overflow-x: auto; background: #111827; border-radius: 6px; padding: 10px; margin: 8px 0; white-space: pre-wrap; }
  .msg.bot pre code { background: none; padding: 0; }
  .msg.bot a { color: #90cdf4; }
  .msg.bot .table-wrap { overflow-x: auto; margin: 10px 0; border: 1px solid #2d3748; border-radius: 6px; }
  .msg.bot table { width: 100%; min-width: max-content; border-collapse: collapse; white-space: normal; }
  .msg.bot th, .msg.bot td { padding: 8px 10px; text-align: left; vertical-align: top; border-bottom: 1px solid #2d3748; }
  .msg.bot th { color: #f7fafc; background: #111827; font-weight: 600; }
  .msg.bot tr:last-child td { border-bottom: 0; }
  .msg.typing { display: flex; align-items: center; gap: 8px; color: #a0aec0; font-style: italic; }
  .typing-dots { display: inline-flex; gap: 3px; }
  .typing-dots i { width: 5px; height: 5px; border-radius: 50%; background: #63b3ed; animation: pulse 1.2s infinite ease-in-out; }
  .typing-dots i:nth-child(2) { animation-delay: 0.15s; }
  .typing-dots i:nth-child(3) { animation-delay: 0.3s; }
  @keyframes pulse { 0%, 60%, 100% { opacity: .3; transform: scale(.8); } 30% { opacity: 1; transform: scale(1); } }
  .msg.interrupt { align-self: flex-start; background: #744210; border: 1px solid #d69e2e; color: #fefcbf; width: 100%; max-width: 100%; }
  .msg.error { background: #742a2a; border: 1px solid #fc8181; }
  .interrupt-actions { display: flex; gap: 8px; margin-top: 12px; }
  .interrupt-actions button { padding: 6px 16px; border-radius: 6px; border: none; cursor: pointer; font-size: 13px; font-weight: 600; }
  .btn-approve { background: #276749; color: #fff; }
  .btn-reject  { background: #822727; color: #fff; }
  #input-row { padding: 16px 24px; background: #1a1d2e; border-top: 1px solid #2d3748; display: flex; gap: 10px; }
  #msg-input { flex: 1; background: #2d3748; border: 1px solid #4a5568; color: #e2e8f0; border-radius: 8px; padding: 10px 14px; font-size: 14px; resize: none; }
  #msg-input:focus { outline: none; border-color: #63b3ed; }
  #send-btn { background: #2b6cb0; color: #fff; border: none; border-radius: 8px; padding: 10px 20px; cursor: pointer; font-weight: 600; }
  #send-btn:disabled { opacity: 0.5; cursor: not-allowed; }
  #trigger-check:disabled { opacity: 0.45; cursor: not-allowed; }
  .shortcuts { display: flex; gap: 8px; padding: 8px 24px; flex-wrap: wrap; }
  .shortcut { background: #1a1d2e; border: 1px solid #2d3748; color: #a0aec0; border-radius: 6px; padding: 4px 12px; font-size: 12px; cursor: pointer; }
  .shortcut:hover { border-color: #63b3ed; color: #63b3ed; }
  .todos { font-size: 12px; color: #a0aec0; padding: 4px 0; }
  .todos span { margin-right: 10px; }
</style>
</head>
<body>
<header>
  <h1>☸ SRE Bot</h1>
  <span class="badge">Kubernetes</span>
  <span class="badge" id="slack-badge">Slack: checking...</span>
  <span class="badge" id="status-badge">Ready</span>
  <button id="trigger-check" onclick="triggerCheck()" style="margin-left:auto;background:#2d3748;color:#a0aec0;border:1px solid #4a5568;border-radius:6px;padding:4px 12px;font-size:12px;cursor:pointer">▶ Trigger Check Now</button>
</header>
<div id="chat"></div>
<div class="shortcuts">
  <span class="shortcut" onclick="quickSend('Run a full cluster health audit across all namespaces')">🔍 Full Audit</span>
  <span class="shortcut" onclick="quickSend('Check all pods for issues across all namespaces')">🔴 Pods</span>
  <span class="shortcut" onclick="quickSend('Analyze scaling and HPA configuration')">📈 Scaling</span>
  <span class="shortcut" onclick="quickSend('Analyze CPU and memory performance')">⚡ Performance</span>
  <span class="shortcut" onclick="quickSend('Scan logs for errors and anomalies')">📋 Logs</span>
</div>
<div id="input-row">
  <textarea id="msg-input" rows="2" placeholder="Ask the SRE bot..." onkeydown="onKey(event)"></textarea>
  <button id="send-btn" onclick="sendMessage()">Send</button>
</div>
<script src="/assets/markdown-it.min.js"></script>
<script>
let sessionId = null;
let eventSource = null;
let progressMessage = null;
let progressStartedAt = null;
let progressLabel = '';
let progressTimer = null;
let slackEnabled = false;

fetch('/health').then(r=>r.json()).then(d=>{
  slackEnabled = Boolean(d.slack_enabled);
  document.getElementById('slack-badge').textContent = 'Slack: ' + (slackEnabled ? 'on' : 'off');
  document.getElementById('slack-badge').style.color = slackEnabled ? '#68d391' : '#fc8181';
  const trigger = document.getElementById('trigger-check');
  trigger.disabled = !slackEnabled;
  trigger.title = slackEnabled
    ? 'Run a health check and deliver the summary to Slack.'
    : 'Slack integration is required.';
}).catch(() => {
  document.getElementById('slack-badge').textContent = 'Slack: unavailable';
});

function escapeHtml(text) {
  return String(text).replace(/[&<>"']/g, c => ({'&':'&amp;', '<':'&lt;', '>':'&gt;', '"':'&quot;', "'":'&#39;'}[c]));
}
const markdown = window.markdownit({html: false}).disable('image');
// Recognize adjacent tables without a blank line using the library's table rule.
const tableRuler = window.markdownit().block.ruler;
tableRuler.enableOnly('table');
const tableRule = tableRuler.getRules('')[0];
markdown.block.ruler.before('table', 'adjacent_table', (state, start, end, silent) =>
  silent && state.parentType === 'table' && tableRule(state, start, end, true),
  {alt: ['blockquote']});
markdown.renderer.rules.table_open = () => '<div class="table-wrap"><table>';
markdown.renderer.rules.table_close = () => '</table></div>';
markdown.renderer.rules.link_open = (tokens, index, options, env, renderer) => {
  tokens[index].attrSet('target', '_blank');
  tokens[index].attrSet('rel', 'noopener noreferrer');
  return renderer.renderToken(tokens, index, options);
};
function renderInline(text) { return markdown.renderInline(String(text)); }
function renderMarkdown(text) { return markdown.render(String(text)); }
function appendMsg(text, cls, markdown = false) {
  const chat = document.getElementById('chat');
  const div = document.createElement('div');
  div.className = 'msg ' + cls + (markdown ? ' markdown' : '');
  if (markdown) div.innerHTML = renderMarkdown(text);
  else div.textContent = text;
  chat.appendChild(div);
  chat.scrollTop = chat.scrollHeight;
  return div;
}
function setStatus(s) { document.getElementById('status-badge').textContent = s; }
function setInputEnabled(v) {
  document.getElementById('send-btn').disabled = !v;
  document.getElementById('msg-input').disabled = !v;
}
function beginProgress(label) {
  endProgress();
  progressStartedAt = Date.now();
  progressLabel = label;
  progressMessage = appendMsg('', 'bot typing');
  progressMessage.innerHTML = `<span class="typing-dots"><i></i><i></i><i></i></span><span>${escapeHtml(label)}</span>`;
  updateProgress();
  progressTimer = window.setInterval(updateProgress, 1000);
}
function updateProgress(label) {
  if (!progressMessage) return;
  if (label) progressLabel = label;
  const elapsed = Math.max(1, Math.round((Date.now() - progressStartedAt) / 1000));
  progressMessage.lastElementChild.textContent = `${progressLabel} (${elapsed}s)`;
}
function endProgress() {
  if (progressTimer) window.clearInterval(progressTimer);
  if (progressMessage) progressMessage.remove();
  progressMessage = null;
  progressStartedAt = null;
  progressLabel = '';
  progressTimer = null;
}
async function sendMessage() {
  const input = document.getElementById('msg-input');
  const text = input.value.trim(); if (!text) return;
  input.value = '';
  appendMsg(text, 'user');
  setInputEnabled(false); setStatus('Running...');
  beginProgress('Analyzing your request…');
  try {
    const res = await fetch('/api/chat', {
      method: 'POST', headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({message: text, session_id: sessionId}),
    });
    if (!res.ok) throw new Error(await res.text());
    const data = await res.json();
    sessionId = data.session_id;
    updateProgress('Inspecting the cluster…');
    listenForEvents();
  } catch (error) {
    endProgress(); appendMsg('Error: ' + error.message, 'error'); setStatus('Error'); setInputEnabled(true);
  }
}
function listenForEvents() {
  if (eventSource) eventSource.close();
  eventSource = new EventSource('/api/sessions/' + sessionId + '/events');
  eventSource.onmessage = (e) => {
    const ev = JSON.parse(e.data);
    if (ev.type === 'done') {
      endProgress(); appendMsg(ev.data, 'bot', true); setStatus('Ready'); setInputEnabled(true); eventSource.close();
    } else if (ev.type === 'interrupt') {
      endProgress(); showInterrupt(ev.data); setStatus('Approval Required'); eventSource.close();
    } else if (ev.type === 'error') {
      endProgress(); appendMsg('Error: ' + ev.data, 'error'); setStatus('Error'); setInputEnabled(true); eventSource.close();
    } else if (ev.type === 'heartbeat') {
      updateProgress('Still working…');
    } else if (ev.type === 'todos') {
      showTodos(ev.data);
    }
  };
  eventSource.onerror = () => updateProgress('Waiting for the agent…');
}
function showInterrupt(data) {
  const chat = document.getElementById('chat');
  const div = document.createElement('div');
  div.className = 'msg interrupt';
  div.innerHTML = '<strong>⚠ Approval Required</strong> <em style="font-size:11px">(also sent to Slack)</em><br><pre style="margin-top:8px;font-size:12px;white-space:pre-wrap">' + data.join('\\n') + '</pre>';
  const actions = document.createElement('div');
  actions.className = 'interrupt-actions';
  const ab = document.createElement('button'); ab.className='btn-approve'; ab.textContent='✓ Approve';
  ab.onclick = () => respond('approve', div);
  const rb = document.createElement('button'); rb.className='btn-reject'; rb.textContent='✗ Reject';
  rb.onclick = () => { const reason = prompt('Reason (optional):') || ''; respond('reject', div, reason); };
  actions.appendChild(ab); actions.appendChild(rb); div.appendChild(actions);
  chat.appendChild(div); chat.scrollTop = chat.scrollHeight;
}
async function respond(decision, div, reason) {
  div.remove(); setStatus('Running...');
  beginProgress('Continuing with your decision…');
  const body = decision === 'reject' ? {session_id: sessionId, reason: reason||''} : {session_id: sessionId};
  try {
    const res = await fetch('/api/' + decision, {method:'POST', headers:{'Content-Type':'application/json'}, body: JSON.stringify(body)});
    if (!res.ok) throw new Error(await res.text());
    listenForEvents();
  } catch (error) {
    endProgress(); appendMsg('Error: ' + error.message, 'error'); setStatus('Error'); setInputEnabled(true);
  }
}
function showTodos(todos) {
  const icons = {completed:'✅', in_progress:'🔄', pending:'⏳'};
  const existing = document.getElementById('todos-bar');
  if (existing) existing.remove();
  const chat = document.getElementById('chat');
  const div = document.createElement('div');
  div.id = 'todos-bar'; div.className = 'todos';
  div.innerHTML = todos.map(t => `<span>${icons[t.status]||'•'} ${t.content}</span>`).join('');
  chat.appendChild(div); chat.scrollTop = chat.scrollHeight;
}
async function triggerCheck() {
  if (!slackEnabled) return;
  const trigger = document.getElementById('trigger-check');
  trigger.disabled = true;
  try {
    const res = await fetch('/api/trigger-check', {method:'POST'});
    if (!res.ok) throw new Error(await res.text());
    appendMsg('Slack health check started. Its summary will be delivered to Slack.', 'bot');
  } catch (error) {
    appendMsg('Error: ' + error.message, 'error');
  } finally {
    trigger.disabled = false;
  }
}
function quickSend(text) { document.getElementById('msg-input').value = text; sendMessage(); }
function onKey(e) { if (e.key === 'Enter' && !e.shiftKey) { e.preventDefault(); sendMessage(); } }
</script>
</body>
</html>
"""

if __name__ == "__main__":
    import uvicorn
    from config import API_PORT
    uvicorn.run("api:app", host="0.0.0.0", port=API_PORT, reload=False)
