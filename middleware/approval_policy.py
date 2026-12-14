"""Batched HITL plus policy preflight and execution-time authorization."""
from __future__ import annotations

import asyncio
import json
import logging
import uuid
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import asdict
from datetime import datetime, timezone
from typing import Annotated, NotRequired

from langchain.agents.middleware import AgentState, HumanInTheLoopMiddleware, InterruptOnConfig
from langchain.agents.middleware.types import PrivateStateAttr
from langchain_core.messages import AIMessage, ToolMessage
from langgraph.func import task

import autonomy
import verification
from policy import WRITE_TOOLS, PolicyDenied, evaluate, load_policy
from tools import READ_TOOLS
from tools import kubernetes_write as writes

log = logging.getLogger(__name__)


class ApprovalState(AgentState):
    governance_plans: NotRequired[Annotated[dict, PrivateStateAttr]]
    hitl_edited_tool_calls: NotRequired[Annotated[dict, PrivateStateAttr]]


_KNOWN_NON_CLUSTER_WRITES = frozenset({
    "task", "write_todos", "ls", "glob", "grep", "read_file", "read_file_lines", "write_file", "edit_file", "delete",
    "check_resolution_memory", "send_slack_notification", "search_tools", "list_tools",
})
_SAFE_TOOL_NAMES = frozenset(tool.name for tool in READ_TOOLS) | _KNOWN_NON_CLUSTER_WRITES


# Set only by trusted API/Slack handlers after the durable quorum claim, never
# from graph input or configurable keys supplied by a caller/model.
_grants = ContextVar("governance_grants", default=())
_session = ContextVar("governance_session", default=None)
_db = None
_on_executed = None
_auto_enabled = False


def configure(*, db, on_executed, auto_enabled=False):
    global _db, _on_executed, _auto_enabled
    _db, _on_executed, _auto_enabled = db, on_executed, auto_enabled


@contextmanager
def execution_scope(session, grants=()):
    a, b = _session.set(session), _grants.set(tuple(grants))
    try:
        yield
    finally:
        _grants.reset(b)
        _session.reset(a)


def get_tool(name):
    return getattr(writes, name, None) if name in WRITE_TOOLS else None


def _workload(changes):
    if not changes or len(changes) != 1:
        return None
    operation, kind, ns, name = changes[0]["target"]
    if kind not in {"deployment", "deployment_scale"} or operation == "delete":
        return None
    return ns, name


def prepare(name, args, *, assess_auto=False):
    """Return a serializable plan suitable for checkpointing and presentation."""
    policy = load_policy()
    if len(json.dumps(args)) > 64_000:
        raise PolicyDenied("write input exceeds preview size limit")
    evaluate(policy, name, args)
    tool = get_tool(name)
    if tool is None:
        raise PolicyDenied("tool has no supported preview")
    changes = writes.preview_write(tool, args)
    verdict = evaluate(policy, name, args, changes)
    workload = _workload(changes)
    baseline = finding = None
    if workload:
        try:
            snap = verification.observe(*workload)
            baseline = {**asdict(snap), "failures": sorted(snap.failures)}
            finding = verification.match_finding(_db, snap, *workload)
        except Exception as exc:
            log.debug("Could not observe pre-write deployment (%s)", type(exc).__name__)
    eligible = bool(assess_auto and _auto_enabled and getattr(_session.get(), "auto_authorized", False) and autonomy.eligible(_db, verdict, name, args, finding, changes))
    return {
        "signature": autonomy.signature(name, args), "approvals": verdict.approvals,
        "tiers": list(verdict.tiers), "auto": eligible and autonomy.mode() == "auto",
        "suggest": eligible and autonomy.mode() == "suggest", "changes": changes,
        "baseline": baseline, "finding": finding, "workload": list(workload) if workload else None,
    }


def _plain_plan(name, args, description):
    now = datetime.now(timezone.utc)
    policy = load_policy()
    # An incident action has no canonical Kubernetes namespace. A global
    # freeze applies; namespace-specific freezes apply only to Kubernetes.
    if any(not w.namespaces and w.parse(w.start) <= now < w.parse(w.end) for w in policy.freezes):
        raise PolicyDenied("a global freeze applies to non-Kubernetes writes")
    return {"signature": autonomy.signature(name, args), "approvals": 1, "auto": False,
            "plain": True, "description": description, "changes": [], "tiers": []}


def _try_plain_plan(name, args, description):
    try:
        return {**_plain_plan(name, args, description), "review_key": uuid.uuid4().hex}
    except PolicyDenied as exc:
        return {"denied": str(exc)}
    except Exception:
        return {"denied": "Policy configuration could not be validated."}


def _try_plan(name, args):
    try:
        return {**prepare(name, args, assess_auto=True), "review_key": uuid.uuid4().hex}
    except PolicyDenied as exc:
        return {"denied": str(exc)}
    except Exception as exc:
        log.info("Policy preview refused for %s (%s)", name, type(exc).__name__)
        return {"denied": "Policy or Kubernetes server dry-run could not validate the action."}


# A replay uses the exact same plan and `when` decision even if policy, history
# or Kubernetes changed during the interrupt. The write boundary rechecks them.
_prepare_task = task(_try_plan)
_plain_task = task(_try_plain_plan)


def _describe(tool_call, state, runtime):
    return json.dumps(state["governance_plans"][tool_call["id"]], separators=(",", ":"))


def _needs_review(request):
    return not request.state["governance_plans"][request.tool_call["id"]]["auto"]


INTERRUPT_ON: dict[str, InterruptOnConfig] = {
    name: {"allowed_decisions": ["approve", "edit", "reject"], "description": _describe, "when": _needs_review}
    for name in WRITE_TOOLS
}


def _tool_error(tool_call, reason):
    return ToolMessage(content=f"Change refused: {reason}", tool_call_id=tool_call["id"], status="error", name=tool_call["name"])


def _fingerprints(plan):
    return [(c["target"], c["before_hash"], c["after_hash"], c.get("deployment_owner")) for c in plan["changes"]]


def execute_approved(name, args, approved, start, *, automatic=False, action_id="", call_id=""):
    """Apply exactly the approved proposal, with fresh policy/preview and CAS."""
    if not approved or approved["signature"] != autonomy.signature(name, args):
        raise PolicyDenied("no exact proposal was authorized by the approval service")
    fresh = prepare(name, args, assess_auto=automatic)
    if (_fingerprints(approved) != _fingerprints(fresh) or fresh["approvals"] > approved["approvals"]
            or fresh["tiers"] != approved["tiers"]):
        raise PolicyDenied("live state or approval requirements changed; ask for a new proposal")
    if automatic:
        finding = fresh["finding"]
        if not fresh["auto"] or fresh["finding"] != approved["finding"] or not _db.claim_autonomy(
            finding["fingerprint"], finding["first_seen"], fresh["signature"], autonomy.minimum_confirmations(),
        ):
            raise PolicyDenied("earned autonomy no longer applies or was already used for this episode")
    result, complete = writes.run_guarded(start, fresh["changes"])
    if _on_executed:
        try:
            _on_executed(
                _session.get(), name, args, fresh, automatic,
                complete and (writes.mutation_succeeded(result) if isinstance(result, str) else (
                    isinstance(result, ToolMessage) and result.status != "error" and writes.mutation_succeeded(result.content)
                )), action_id or call_id,
            )
        except Exception:
            log.exception("Could not schedule verification")
    return result


class ApprovalPolicyMiddleware(HumanInTheLoopMiddleware):
    """Use the same gate on every graph capable of calling mutation tools."""

    state_schema = ApprovalState

    def __init__(self, *, gated_tools=(), allowed_nonwrites=(), plain_hitl_tools=None):
        self._plain = {name: config.get("description") if isinstance(config, dict) else config
                       for name, config in (plain_hitl_tools or {}).items()}
        if any(not isinstance(desc, str) or not desc for desc in self._plain.values()):
            raise ValueError("Plain HITL tools need a nonempty description")
        if set(self._plain) & WRITE_TOOLS:
            raise ValueError("Plain HITL cannot bypass the Kubernetes policy and preview")
        self._gated = WRITE_TOOLS | self._plain.keys() | frozenset(getattr(tool, "name", tool) for tool in gated_tools)
        self._nonwrites = _SAFE_TOOL_NAMES | frozenset(getattr(tool, "name", tool) for tool in allowed_nonwrites)
        default = {"allowed_decisions": ["approve", "edit", "reject"], "description": _describe, "when": _needs_review}
        super().__init__(interrupt_on={name: (
            {**default, "allowed_decisions": ["approve", "reject"]} if name in self._plain
            else INTERRUPT_ON.get(name, default)
        ) for name in self._gated})

    def gated_tool_names(self) -> frozenset[str]:
        return frozenset(self._gated)

    def _requires_gate(self, name):
        return name in self._gated or name not in self._nonwrites

    def after_model(self, state, runtime):
        message = next((m for m in reversed(state.get("messages", [])) if isinstance(m, AIMessage)), None)
        if not message or not any(self._requires_gate(c["name"]) for c in message.tool_calls):
            return {"governance_plans": {}, "hitl_edited_tool_calls": {}}
        # Do not let multiple individually-valid actions bypass batch limits.
        write_count = sum(self._requires_gate(c["name"]) for c in message.tool_calls)
        plans, denied, filtered = {}, [], []
        for call in message.tool_calls:
            if self._requires_gate(call["name"]):
                if write_count != 1:
                    plan = {"denied": "Only one mutation tool call may be proposed per turn."}
                elif call["name"] in self._plain:
                    plan = _plain_task(call["name"], call["args"], self._plain[call["name"]]).result()
                else:
                    plan = _prepare_task(call["name"], call["args"]).result()
                if "denied" in plan:
                    denied.append(_tool_error(call, plan["denied"]))
                    continue
                plans[call["id"]] = plan
            filtered.append(call)
        updated = message.model_copy(update={"tool_calls": filtered})
        scoped = {**state, "messages": [*state["messages"][:-1], updated], "governance_plans": plans}
        output = super().after_model(scoped, runtime) or {"hitl_edited_tool_calls": {}}
        revised_message, *rejections = output.get("messages", [updated])
        revised = {c["id"]: c for c in revised_message.tool_calls}
        # Answer denied/rejected calls rather than creating orphan tool results.
        # LangChain will dispatch only calls that lack a matching ToolMessage.
        recorded = message.model_copy(update={"tool_calls": [revised.get(c["id"], c) for c in message.tool_calls]})
        return {**output, "messages": [recorded, *rejections, *denied], "governance_plans": plans}

    async def aafter_model(self, state, runtime):
        return await asyncio.to_thread(self.after_model, state, runtime)

    def wrap_tool_call(self, request, handler):
        def guard(effective):
            call = effective.tool_call
            name = call["name"]
            if not self._requires_gate(name):
                return handler(effective)
            plan = effective.state.get("governance_plans", {}).get(call["id"], {})
            automatic = plan.get("auto", False)
            review_key = plan.get("review_key")
            grant = next((g for g in _grants.get() if review_key and g.get("review_key") == review_key
                          and g["name"] == name and g["args"] == call["args"]), None)
            try:
                if name in self._plain:
                    fresh = _plain_plan(name, call["args"], self._plain[name])
                    if not grant or (grant.get("plan") or {}).get("signature") != fresh["signature"]:
                        return _tool_error(call, "no exact proposal was authorized by the approval service")
                    return handler(effective)
                return execute_approved(name, call["args"], plan if automatic else (grant or {}).get("plan"),
                                        lambda: handler(effective), automatic=automatic,
                                        action_id=(grant or {}).get("id", ""), call_id=call["id"])
            except PolicyDenied as exc:
                return _tool_error(call, str(exc))
            except Exception as exc:
                log.info("Write recheck refused for %s (%s)", name, type(exc).__name__)
                return _tool_error(call, "Could not revalidate or execute the approved write.")

        return super().wrap_tool_call(request, guard)

    async def awrap_tool_call(self, request, handler):
        if not self._requires_gate(request.tool_call["name"]):
            return await handler(request)
        # Tools use the synchronous Kubernetes client. Execute off the event loop.
        loop = asyncio.get_running_loop()
        return await asyncio.to_thread(
            self.wrap_tool_call, request, lambda r: asyncio.run_coroutine_threadsafe(handler(r), loop).result(),
        )
