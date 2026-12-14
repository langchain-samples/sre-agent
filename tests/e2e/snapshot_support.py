"""Scoped capture and offline replay of the classifier inputs (only disposable kind data)."""

import re
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace as Obj

REPLAY_NOW = datetime(2026, 1, 1, tzinfo=UTC)


def capture(cluster, raw_pods, audit, namespace, now):
    def ts(stamp):
        return round((now - stamp).total_seconds()) if stamp else None

    def term(state):
        t = state.terminated if state else None
        return (
            {"reason": t.reason, "exit_code": t.exit_code, "ago": ts(t.finished_at)}
            if t
            else None
        )

    job_aliases = {
        obj["name"]: f"workload-{i:08d}"
        for i, obj in enumerate((obj for obj in audit if obj["kind"] == "Job"), start=1)
    }

    def alias(name):
        return re.sub(
            r"workload-\d{8,}(?=-|$)",
            lambda m: job_aliases.get(m.group(), m.group()),
            name,
        )

    pods = [
        {
            "name": alias(p.metadata.name),
            "phase": p.status.phase,
            "ago": ts(p.metadata.creation_timestamp),
            "containers": [
                {
                    "ready": c.ready,
                    "restarts": c.restart_count,
                    "waiting": c.state.waiting.reason
                    if c.state and c.state.waiting
                    else None,
                    "term": term(c.state),
                    "last_term": term(c.last_state),
                }
                for c in (p.status.container_statuses or [])
            ],
        }
        for p in raw_pods
    ]
    # Allowlist; drop all event messages, errors and out-of-scenario resources.
    # These manifests create no HPAs, attached PVs, or metrics server. Preserve
    # only the scoped collections we actually exercise rather than dumping APIs.
    collected = {
        "nodes": [],
        "hpas": [],
        "errors": [],
        "node_metrics": [],
        "pod_metrics": {},
        "pvc_usage": {},
    }
    allow = {
        "pods": (
            "namespace",
            "name",
            "status",
            "restarts",
            "age",
            "ready",
            "last_termination",
            "last_exit_code",
            "last_termination_min_ago",
        ),
        "unhealthy_pods": (
            "namespace",
            "name",
            "status",
            "restarts",
            "age",
            "ready",
            "last_termination",
            "last_exit_code",
            "last_termination_min_ago",
        ),
        "deployments": ("namespace", "name", "desired", "ready", "available"),
        "events": ("namespace", "object", "reason", "count", "age_min"),
    }
    for key, fields in allow.items():
        collected[key] = [
            {field: obj.get(field) for field in fields}
            for obj in cluster[key]
            if obj["namespace"] == namespace
        ]
    for event in collected["events"]:
        event["message"] = ""
    for key in ("pods", "unhealthy_pods"):
        for pod in collected[key]:
            pod["name"] = alias(pod["name"])
    for event in collected["events"]:
        event["object"] = alias(event["object"])
    audit = [dict(obj, name=alias(obj["name"])) for obj in audit]
    return {
        "version": 1,
        "namespace": namespace,
        "collected": collected,
        "raw_pods": pods,
        "audit": audit,
    }


def replay(record, now=REPLAY_NOW):
    from scheduler import _classify_pod

    def ts(seconds_ago):
        return now - timedelta(seconds=seconds_ago) if seconds_ago is not None else None

    def term(data):
        return (
            Obj(
                reason=data["reason"],
                exit_code=data["exit_code"],
                finished_at=ts(data["ago"]),
            )
            if data
            else None
        )

    data = {**record["collected"], "pods": [], "unhealthy_pods": []}
    recorded = {p["name"]: p for p in record["collected"]["pods"]}
    for p in record["raw_pods"]:
        states = [
            Obj(
                ready=c["ready"],
                restart_count=c["restarts"],
                state=Obj(
                    waiting=Obj(reason=c["waiting"]) if c["waiting"] else None,
                    terminated=term(c["term"]),
                ),
                last_state=Obj(terminated=term(c["last_term"])),
            )
            for c in p["containers"]
        ]
        pod = Obj(
            metadata=Obj(creation_timestamp=ts(p["ago"])),
            status=Obj(phase=p["phase"], container_statuses=states),
        )
        bad, status, extra = _classify_pod(pod, now)
        info = dict(recorded[p["name"]], status=status)
        info.update(extra)
        info["restarts"] = sum(c["restarts"] or 0 for c in p["containers"])
        data["pods"].append(info)
        if bad:
            data["unhealthy_pods"].append(info)
    return data
