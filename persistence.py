"""Durable state: langgraph checkpoints, sessions, HITL audit, monitoring state.

Everything the bot needed to survive a restart used to live in process memory —
``MemorySaver``, ``InMemoryStore``, and ``api._sessions``. A pod replacement
orphaned every pending HITL approval: the Slack Approve button stayed live but
the session behind it was gone, so the click dead-ended and the proposed cluster
change could neither be applied nor properly rejected.

This module backs all of that with Postgres.

Degradation is deliberate. If ``DATABASE_URL`` is unset (local CLI use) or the
database is unreachable at startup, the process falls back to in-memory
equivalents and logs loudly rather than refusing to boot. The bot runs *inside*
the cluster hosting its own database, so a cluster problem must not also take
away the operator's ability to ask the bot about it. ``/health`` reports which
mode is live so the degradation is never silent.
"""
from __future__ import annotations

import logging
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any, Optional

from monitor_state import ReportDiff, StoredFinding

log = logging.getLogger("sre-agent.persistence")


SCHEMA = """
CREATE TABLE IF NOT EXISTS sessions (
    id                text PRIMARY KEY,
    thread_id         text NOT NULL,
    status            text NOT NULL,
    source            text NOT NULL DEFAULT 'api',
    pending_decisions integer NOT NULL DEFAULT 1,
    pending_actions   jsonb,
    interrupt_data    jsonb,
    last_response     text,
    slack_message_ts  text,
    slack_channel     text,
    slack_thread_ts   text,
    created_at        timestamptz NOT NULL DEFAULT now(),
    updated_at        timestamptz NOT NULL DEFAULT now()
);

-- Append-only. Nothing in this module issues UPDATE or DELETE against it: the
-- point is an immutable record of who authorised each cluster mutation.
CREATE TABLE IF NOT EXISTS hitl_audit (
    id         bigserial PRIMARY KEY,
    ts         timestamptz NOT NULL DEFAULT now(),
    session_id text NOT NULL,
    thread_id  text,
    actor      text,
    actor_id   text,
    decision   text NOT NULL,
    source     text,
    tool_name  text,
    tool_args  jsonb,
    result     text
);
CREATE INDEX IF NOT EXISTS hitl_audit_session_idx ON hitl_audit (session_id, ts DESC);
CREATE INDEX IF NOT EXISTS hitl_audit_ts_idx ON hitl_audit (ts DESC);

CREATE TABLE IF NOT EXISTS finding_state (
    fingerprint   text PRIMARY KEY,
    namespace     text NOT NULL DEFAULT '',
    kind          text NOT NULL DEFAULT '',
    resource_name text NOT NULL DEFAULT '',
    reason        text NOT NULL DEFAULT '',
    severity      text NOT NULL,
    title         text NOT NULL DEFAULT '',
    detail        text NOT NULL DEFAULT '',
    first_seen    timestamptz NOT NULL DEFAULT now(),
    last_seen     timestamptz NOT NULL DEFAULT now(),
    times_seen    integer NOT NULL DEFAULT 1,
    resolved_at   timestamptz,
    ack_until     timestamptz
);
CREATE INDEX IF NOT EXISTS finding_state_open_idx
    ON finding_state (last_seen DESC) WHERE resolved_at IS NULL;

-- Maps a posted report to the fingerprints it covered, so the Slack "Ack"
-- button can carry a short opaque id instead of a fingerprint list that would
-- blow past Slack's 2000-character button value limit.
CREATE TABLE IF NOT EXISTS monitor_reports (
    report_id    text PRIMARY KEY,
    created_at   timestamptz NOT NULL DEFAULT now(),
    fingerprints jsonb NOT NULL
);

CREATE TABLE IF NOT EXISTS monitor_meta (
    key   text PRIMARY KEY,
    value text
);

-- Correlates a tracked finding (by fingerprint) with a write-tool call that
-- was approved while it was open and that it did not outlive. A fingerprint
-- can have more than one distinct known fix over its history (e.g. sometimes
-- a scale fixed it, sometimes a restart did), so the PK includes tool_name.
CREATE TABLE IF NOT EXISTS resolution_memory (
    fingerprint        text NOT NULL,
    tool_name          text NOT NULL,
    tool_args          jsonb NOT NULL,
    first_confirmed_at timestamptz NOT NULL DEFAULT now(),
    last_confirmed_at  timestamptz NOT NULL DEFAULT now(),
    times_confirmed    integer NOT NULL DEFAULT 1,
    last_actor         text NOT NULL DEFAULT '',
    PRIMARY KEY (fingerprint, tool_name)
);
CREATE INDEX IF NOT EXISTS resolution_memory_fingerprint_idx ON resolution_memory (fingerprint);

ALTER TABLE hitl_audit ADD COLUMN IF NOT EXISTS governance jsonb;
ALTER TABLE finding_state ADD COLUMN IF NOT EXISTS first_acked_at timestamptz;
ALTER TABLE finding_state ADD COLUMN IF NOT EXISTS acked_as_noise boolean NOT NULL DEFAULT false;
ALTER TABLE resolution_memory ADD COLUMN IF NOT EXISTS verified boolean;
ALTER TABLE resolution_memory ADD COLUMN IF NOT EXISTS times_verified integer NOT NULL DEFAULT 0;

CREATE TABLE IF NOT EXISTS pending_action_approvals (
    action_id text NOT NULL,
    identity text NOT NULL,
    ts timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (action_id, identity)
);
CREATE TABLE IF NOT EXISTS verification_outcomes (
    action_id text PRIMARY KEY,
    fingerprint text,
    episode_started timestamptz,
    fix_signature text NOT NULL,
    automatic boolean NOT NULL,
    verified boolean NOT NULL,
    ts timestamptz NOT NULL DEFAULT now()
);
CREATE TABLE IF NOT EXISTS autonomy_claims (
    fingerprint text NOT NULL,
    episode_started timestamptz NOT NULL,
    PRIMARY KEY (fingerprint, episode_started)
);
CREATE TABLE IF NOT EXISTS autonomy_disabled (fingerprint text PRIMARY KEY);
CREATE INDEX IF NOT EXISTS verification_fingerprint_idx ON verification_outcomes (fingerprint, fix_signature);

"""

# How far back a resolved finding is still remembered. Keeps flap detection
# working ("this came back for the 4th time this week") while bounding the table.
_RESOLVED_RETENTION_DAYS = 7


class NullDatabase:
    """No-op implementation used when Postgres is unavailable.

    Same surface as :class:`PostgresDatabase` so callers never branch on
    ``if db:``. Monitoring degrades to its old stateless behaviour (every run
    looks new) and the audit log is dropped — hence the startup warning.
    """

    kind = "memory"
    available = False

    def setup(self) -> None:  # pragma: no cover - trivial
        pass

    def close(self) -> None:  # pragma: no cover - trivial
        pass

    def save_session(self, session: dict) -> None:
        pass

    def load_session(self, session_id: str) -> Optional[dict]:
        return None

    def record_decision(self, **kwargs) -> None:
        log.info(
            "[NO AUDIT DB] HITL %s on session=%s by actor=%s tool=%s",
            kwargs.get("decision"), kwargs.get("session_id"),
            kwargs.get("actor"), kwargs.get("tool_name"),
        )

    def recent_decisions(self, limit: int = 50) -> list[dict]:
        return []

    def load_tracked_findings(self) -> dict[str, StoredFinding]:
        return {}

    def apply_diff(self, diff: ReportDiff, now: Optional[datetime] = None) -> None:
        pass

    def save_report(self, fingerprints: list[str]) -> Optional[str]:
        return None

    def ack_report(self, report_id: str, hours: int, *, noise: bool = False) -> int:
        return 0

    def next_check_number(self) -> int:
        return 0

    def decisions_since(self, since: datetime, limit: int = 500) -> list[dict]:
        return []

    def record_resolution(
        self, fingerprint: str, tool_name: str, tool_args: Any, actor: str = ""
    ) -> None:
        pass

    def find_known_fixes(self, fingerprint: str) -> list[dict]:
        return []


    def attach_approval_message(self, session_id, proposal_id, ts):
        pass

    def review_proposal(self, session_id, proposal_id, identity, *, reject=False, replacement=None):
        return None

    def verification_findings(self, namespace, name):
        return []

    def record_verification(self, **kwargs):
        pass

    def autonomy_confirmations(self, fingerprint, fix_signature):
        return 0

    def claim_autonomy(self, fingerprint, episode_started, fix_signature, minimum):
        return False

    def sre_metrics(self, interval_minutes):
        return {}


class PostgresDatabase:
    """Postgres-backed state. All SQL is parameterized; no value interpolation."""

    kind = "postgres"
    available = True

    def __init__(self, pool):
        self._pool = pool

    def setup(self) -> None:
        with self._pool.connection() as conn:
            conn.execute(SCHEMA)
        log.info(
            "Postgres schema ready (sessions, hitl_audit, finding_state, "
            "monitor_*, resolution_memory)"
        )

    def close(self) -> None:
        try:
            self._pool.close()
        except Exception:  # pragma: no cover - shutdown best effort
            log.debug("Connection pool close failed", exc_info=True)

    # -- sessions ---------------------------------------------------------

    def save_session(self, session: dict) -> None:
        """Write-through upsert of a session's durable fields."""
        from psycopg.types.json import Jsonb

        with self._pool.connection() as conn:
            conn.execute(
                """
                INSERT INTO sessions (
                    id, thread_id, status, source, pending_decisions,
                    pending_actions, interrupt_data, last_response,
                    slack_message_ts, slack_channel, slack_thread_ts, updated_at
                ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, now())
                ON CONFLICT (id) DO UPDATE SET
                    thread_id        = EXCLUDED.thread_id,
                    status           = EXCLUDED.status,
                    source           = EXCLUDED.source,
                    pending_decisions= EXCLUDED.pending_decisions,
                    pending_actions  = EXCLUDED.pending_actions,
                    interrupt_data   = EXCLUDED.interrupt_data,
                    last_response    = EXCLUDED.last_response,
                    slack_message_ts = EXCLUDED.slack_message_ts,
                    slack_channel    = EXCLUDED.slack_channel,
                    slack_thread_ts  = EXCLUDED.slack_thread_ts,
                    updated_at       = now()
                """,
                (
                    session["id"],
                    session["thread_id"],
                    session["status"],
                    session.get("source", "api"),
                    session.get("pending_decisions", 1),
                    Jsonb(session.get("pending_actions") or []),
                    Jsonb(session.get("interrupt_data") or []),
                    session.get("last_response", ""),
                    session.get("slack_message_ts"),
                    session.get("slack_channel"),
                    session.get("slack_thread_ts"),
                ),
            )

    def load_session(self, session_id: str) -> Optional[dict]:
        with self._pool.connection() as conn:
            cur = conn.execute(
                """
                SELECT id, thread_id, status, source, pending_decisions,
                       pending_actions, interrupt_data, last_response,
                       slack_message_ts, slack_channel, slack_thread_ts
                  FROM sessions
                 WHERE id = %s
                """,
                (session_id,),
            )
            return cur.fetchone()

    # -- audit ------------------------------------------------------------

    def record_decision(
        self,
        session_id: str,
        decision: str,
        thread_id: str = "",
        actor: str = "",
        actor_id: str = "",
        source: str = "",
        tool_name: str = "",
        tool_args: Any = None,
        result: str = "",
        governance: Any = None,
    ) -> None:
        """Append one immutable HITL decision record."""
        from psycopg.types.json import Jsonb

        with self._pool.connection() as conn:
            conn.execute(
                """
                INSERT INTO hitl_audit (
                    session_id, thread_id, actor, actor_id, decision,
                    source, tool_name, tool_args, result, governance
                ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                """,
                (
                    session_id, thread_id, actor, actor_id, decision,
                    source, tool_name, Jsonb(tool_args or {}), (result or "")[:4000], Jsonb(governance),
                ),
            )

    def recent_decisions(self, limit: int = 50) -> list[dict]:
        with self._pool.connection() as conn:
            cur = conn.execute(
                """
                SELECT ts, session_id, actor, actor_id, decision, source,
                       tool_name, tool_args, result, governance
                  FROM hitl_audit
                 ORDER BY ts DESC
                 LIMIT %s
                """,
                (min(max(limit, 1), 500),),
            )
            return list(cur.fetchall())

    def decisions_since(self, since: datetime, limit: int = 500) -> list[dict]:
        """Approved/edited write-tool calls at or after ``since``, newest first.

        Scoped by time rather than count (unlike ``recent_decisions``) because a
        finding can stay open for days, and a global 500-row cap could miss the
        approval that fixed it in a busy cluster.
        """
        with self._pool.connection() as conn:
            cur = conn.execute(
                """
                SELECT ts, tool_name, tool_args, actor
                  FROM hitl_audit
                 WHERE ts >= %s
                   AND decision IN ('approve', 'edit')
                   AND tool_name != ''
                 ORDER BY ts DESC
                 LIMIT %s
                """,
                (since, min(max(limit, 1), 500)),
            )
            return list(cur.fetchall())

    # -- monitoring finding state -----------------------------------------

    def load_tracked_findings(self) -> dict[str, StoredFinding]:
        """Open findings, plus recently-resolved and acked ones.

        Recently-resolved rows are included so a returning problem is reported
        as new again while keeping its cumulative ``times_seen``.
        """
        with self._pool.connection() as conn:
            cur = conn.execute(
                """
                SELECT fingerprint, severity, title, namespace, first_seen,
                       last_seen, times_seen, resolved_at, ack_until
                  FROM finding_state
                 WHERE resolved_at IS NULL
                    OR resolved_at > now() - make_interval(days => %s)
                    OR ack_until > now()
                """,
                (_RESOLVED_RETENTION_DAYS,),
            )
            rows = cur.fetchall()

        return {
            r["fingerprint"]: StoredFinding(
                fingerprint=r["fingerprint"],
                severity=r["severity"],
                title=r["title"],
                namespace=r["namespace"],
                first_seen=r["first_seen"],
                last_seen=r["last_seen"],
                times_seen=r["times_seen"],
                resolved_at=r["resolved_at"],
                ack_until=r["ack_until"],
            )
            for r in rows
        }

    def apply_diff(self, diff: ReportDiff, now: Optional[datetime] = None) -> None:
        """Persist the outcome of one monitoring run, atomically."""
        now = now or datetime.now(timezone.utc)
        seen = diff.active + diff.suppressed

        with self._pool.connection() as conn:
            with conn.transaction():
                for delta in seen:
                    f = delta.finding
                    conn.execute(
                        """
                        INSERT INTO finding_state (
                            fingerprint, namespace, kind, resource_name, reason,
                            severity, title, detail, first_seen, last_seen,
                            times_seen, resolved_at
                        ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, NULL)
                        ON CONFLICT (fingerprint) DO UPDATE SET
                            namespace     = EXCLUDED.namespace,
                            kind          = EXCLUDED.kind,
                            resource_name = EXCLUDED.resource_name,
                            reason        = EXCLUDED.reason,
                            severity      = EXCLUDED.severity,
                            title         = EXCLUDED.title,
                            detail        = EXCLUDED.detail,
                            last_seen     = EXCLUDED.last_seen,
                            times_seen    = EXCLUDED.times_seen,
                            resolved_at   = NULL,
                            -- A finding that had been resolved and came back
                            -- restarts its clock; one that never closed keeps
                            -- the earliest first_seen we know about.
                            acked_as_noise = finding_state.acked_as_noise AND finding_state.resolved_at IS NULL,
                            first_acked_at = CASE WHEN finding_state.resolved_at IS NOT NULL
                                THEN NULL ELSE finding_state.first_acked_at END,
                            first_seen    = CASE
                                WHEN finding_state.resolved_at IS NOT NULL
                                    THEN EXCLUDED.first_seen
                                ELSE LEAST(finding_state.first_seen, EXCLUDED.first_seen)
                            END
                        """,
                        (
                            delta.fingerprint,
                            getattr(f, "namespace", "") or "",
                            getattr(f, "kind", "") or "",
                            getattr(f, "resource_name", "") or "",
                            getattr(f, "reason", "") or "",
                            f.severity,
                            (getattr(f, "title", "") or "")[:500],
                            (getattr(f, "detail", "") or "")[:4000],
                            delta.first_seen,
                            now,
                            delta.times_seen,
                        ),
                    )

                if diff.resolved:
                    conn.execute(
                        """
                        UPDATE finding_state
                           SET resolved_at = %s
                         WHERE fingerprint = ANY(%s)
                        """,
                        (now, [r.fingerprint for r in diff.resolved]),
                    )

    def save_report(self, fingerprints: list[str]) -> Optional[str]:
        """Record which fingerprints a posted report covered; return its id."""
        from psycopg.types.json import Jsonb

        report_id = uuid.uuid4().hex[:12]
        with self._pool.connection() as conn:
            conn.execute(
                "INSERT INTO monitor_reports (report_id, fingerprints) VALUES (%s, %s)",
                (report_id, Jsonb(list(fingerprints))),
            )
        return report_id

    def ack_report(self, report_id: str, hours: int, *, noise: bool = False) -> int:
        """Suppress every finding in a report for ``hours``. Returns rows acked."""
        until = datetime.now(timezone.utc) + timedelta(hours=hours)
        with self._pool.connection() as conn:
            cur = conn.execute(
                "SELECT fingerprints FROM monitor_reports WHERE report_id = %s",
                (report_id,),
            )
            row = cur.fetchone()
            if not row:
                return 0
            fingerprints = list(row["fingerprints"] or [])
            if not fingerprints:
                return 0
            cur = conn.execute(
                """
                UPDATE finding_state
                   SET ack_until = %s, first_acked_at = COALESCE(first_acked_at, now()),
                       acked_as_noise = acked_as_noise OR %s
                 WHERE fingerprint = ANY(%s)
                   AND resolved_at IS NULL
                """,
                (until, noise, fingerprints),
            )
            return cur.rowcount

    # -- meta -------------------------------------------------------------

    def next_check_number(self) -> int:
        """Monotonic counter of completed checks, used to pace the digest."""
        with self._pool.connection() as conn:
            cur = conn.execute(
                """
                INSERT INTO monitor_meta (key, value) VALUES ('check_count', '1')
                ON CONFLICT (key) DO UPDATE
                    SET value = (COALESCE(monitor_meta.value::bigint, 0) + 1)::text
                RETURNING value
                """
            )
            row = cur.fetchone()
        try:
            return int(row["value"])
        except (TypeError, ValueError, KeyError):
            return 0

    # -- resolution memory --------------------------------------------------

    def record_resolution(
        self, fingerprint: str, tool_name: str, tool_args: Any, actor: str = ""
    ) -> None:
        """Remember that ``tool_name``/``tool_args`` resolved ``fingerprint``.

        Upserts on (fingerprint, tool_name): a repeat pairing increments
        ``times_confirmed`` instead of creating a duplicate row, so confidence
        in a known fix grows the more times it is independently observed to work.
        """
        from psycopg.types.json import Jsonb

        with self._pool.connection() as conn:
            conn.execute(
                """
                INSERT INTO resolution_memory (
                    fingerprint, tool_name, tool_args, last_actor
                ) VALUES (%s, %s, %s, %s)
                ON CONFLICT (fingerprint, tool_name) DO UPDATE SET
                    verified          = CASE WHEN resolution_memory.tool_args = EXCLUDED.tool_args
                                             THEN resolution_memory.verified ELSE NULL END,
                    times_verified    = CASE WHEN resolution_memory.tool_args = EXCLUDED.tool_args
                                             THEN resolution_memory.times_verified ELSE 0 END,
                    tool_args         = EXCLUDED.tool_args,
                    last_confirmed_at = now(),
                    times_confirmed   = resolution_memory.times_confirmed + 1,
                    last_actor        = EXCLUDED.last_actor
                """,
                (fingerprint, tool_name, Jsonb(tool_args or {}), actor or ""),
            )

    def find_known_fixes(self, fingerprint: str) -> list[dict]:
        """Known fixes for a fingerprint, most-confirmed and most-recent first."""
        with self._pool.connection() as conn:
            cur = conn.execute(
                """
                SELECT tool_name, tool_args, times_confirmed, verified, times_verified,
                       first_confirmed_at, last_confirmed_at, last_actor
                  FROM resolution_memory
                 WHERE fingerprint = %s
                 ORDER BY times_confirmed DESC, last_confirmed_at DESC
                """,
                (fingerprint,),
            )
            return list(cur.fetchall())


    # -- governance ---------------------------------------------------------

    def attach_approval_message(self, session_id, proposal_id, ts):
        with self._pool.connection() as conn:
            conn.execute("""
                UPDATE sessions SET slack_message_ts = %s, updated_at = now()
                WHERE id = %s AND status = 'interrupted' AND pending_actions -> 0 ->> 'proposal_id' = %s
            """, (ts, session_id, proposal_id))

    def review_proposal(self, session_id, proposal_id, identity, *, reject=False, replacement=None):
        """Single transaction claims resumption, including across API/Slack processes."""
        from psycopg.types.json import Jsonb

        with self._pool.connection() as conn:
            row = conn.execute(
                "SELECT status, pending_actions FROM sessions WHERE id = %s FOR UPDATE", (session_id,)
            ).fetchone()
            actions = row["pending_actions"] if row else None
            if (not row or row["status"] != "interrupted" or not actions
                    or any(a.get("proposal_id") != proposal_id or not a.get("plan") for a in actions)):
                return None
            if replacement:
                conn.execute("UPDATE sessions SET pending_actions = %s, updated_at = now() WHERE id = %s",
                             (Jsonb(replacement), session_id))
                return {"status": "interrupted", "count": 0, "required": replacement[0]["plan"]["approvals"]}
            if reject:
                counts = [0] * len(actions)
            else:
                counts = []
                added = False

                def realm(principal):
                    prefix, sep, _ = principal.partition(":")
                    return prefix if sep and prefix in {"slack", "oidc"} else "configured"

                for action in actions:
                    voters = conn.execute("SELECT identity FROM pending_action_approvals WHERE action_id = %s",
                                          (action["id"],)).fetchall()
                    if voters and any(realm(v["identity"]) != realm(identity) for v in voters):
                        return {"status": "realm_conflict"}
                for action in actions:
                    inserted = conn.execute(
                        "INSERT INTO pending_action_approvals(action_id, identity) VALUES (%s, %s) ON CONFLICT DO NOTHING",
                        (action["id"], identity),
                    )
                    added |= bool(inserted.rowcount)
                    count = conn.execute(
                        "SELECT count(*) AS n FROM pending_action_approvals WHERE action_id = %s", (action["id"],)
                    ).fetchone()["n"]
                    counts.append(count)
            needed = [a["plan"]["approvals"] for a in actions]
            ready = reject or all(n >= m for n, m in zip(counts, needed))
            if ready:
                conn.execute("UPDATE sessions SET status = 'running', updated_at = now() WHERE id = %s", (session_id,))
            return {"status": "running" if ready else "interrupted", "count": min(counts), "required": max(needed),
                    "duplicate": not reject and not added}

    def verification_findings(self, namespace, name):
        from monitor_state import parse_fingerprint

        with self._pool.connection() as conn:
            rows = conn.execute("""
                SELECT fingerprint, reason, first_seen FROM finding_state
                WHERE namespace = %s AND resolved_at IS NULL AND lower(kind) IN ('pod', 'deployment')
                ORDER BY first_seen
            """, (namespace,)).fetchall()
        return [{**r, "first_seen": r["first_seen"].isoformat()} for r in rows
                if (identity := parse_fingerprint(r["fingerprint"])) and identity[2] == name]

    def record_verification(self, *, action_id, finding, tool, args, automatic, verified):
        from autonomy import signature
        from psycopg.types.json import Jsonb

        fingerprint = finding["fingerprint"] if finding else None
        first_seen = finding["first_seen"] if finding else None
        fix_signature = signature(tool, args)
        with self._pool.connection() as conn:
            inserted = conn.execute("""
                INSERT INTO verification_outcomes(action_id, fingerprint, episode_started, fix_signature, automatic, verified)
                VALUES (%s, %s, %s, %s, %s, %s) ON CONFLICT DO NOTHING RETURNING action_id
            """, (action_id, fingerprint, first_seen, fix_signature, automatic, verified)).fetchone()
            if not fingerprint or not inserted:
                return
            if automatic and not verified:
                conn.execute("INSERT INTO autonomy_disabled(fingerprint) VALUES (%s) ON CONFLICT DO NOTHING", (fingerprint,))
            confirmed = conn.execute("""
                SELECT count(DISTINCT episode_started) AS n FROM verification_outcomes
                WHERE fingerprint = %s AND fix_signature = %s AND verified AND NOT automatic
            """, (fingerprint, fix_signature)).fetchone()["n"]
            conn.execute("""
                INSERT INTO resolution_memory(fingerprint, tool_name, tool_args, times_confirmed, verified, times_verified)
                VALUES (%s, %s, %s, 0, %s, %s)
                ON CONFLICT (fingerprint, tool_name) DO UPDATE SET
                    tool_args = EXCLUDED.tool_args, verified = EXCLUDED.verified, times_verified = EXCLUDED.times_verified
            """, (fingerprint, tool, Jsonb(args), verified, confirmed))

    def autonomy_confirmations(self, fingerprint, fix_signature):
        with self._pool.connection() as conn:
            return conn.execute("""
                SELECT count(DISTINCT episode_started) AS n FROM verification_outcomes
                WHERE fingerprint = %s AND fix_signature = %s AND verified AND NOT automatic
                  AND NOT EXISTS (SELECT 1 FROM autonomy_disabled AS d WHERE d.fingerprint = %s)
                  AND NOT EXISTS (
                      SELECT 1 FROM autonomy_claims c WHERE c.fingerprint = %s AND NOT EXISTS (
                          SELECT 1 FROM verification_outcomes v WHERE v.fingerprint = c.fingerprint
                            AND v.episode_started = c.episode_started AND v.automatic
                      )
                  )
            """, (fingerprint, fix_signature, fingerprint, fingerprint)).fetchone()["n"]

    def claim_autonomy(self, fingerprint, episode_started, fix_signature, minimum):
        with self._pool.connection() as conn:
            # Serialize claims with episode transitions and refuse stale evidence.
            finding = conn.execute("""
                SELECT 1 FROM finding_state WHERE fingerprint = %s AND first_seen = %s AND resolved_at IS NULL FOR UPDATE
            """, (fingerprint, episode_started)).fetchone()
            if not finding:
                return False
            row = conn.execute("""
                INSERT INTO autonomy_claims(fingerprint, episode_started)
                SELECT %s, %s WHERE
                    (SELECT count(DISTINCT episode_started) FROM verification_outcomes
                      WHERE fingerprint = %s AND fix_signature = %s AND verified AND NOT automatic) >= %s
                    AND NOT EXISTS (SELECT 1 FROM autonomy_disabled WHERE fingerprint = %s)
                    AND NOT EXISTS (
                        SELECT 1 FROM autonomy_claims c WHERE c.fingerprint = %s AND NOT EXISTS (
                            SELECT 1 FROM verification_outcomes v WHERE v.fingerprint = c.fingerprint
                              AND v.episode_started = c.episode_started AND v.automatic
                        )
                    )
                ON CONFLICT DO NOTHING RETURNING fingerprint
            """, (fingerprint, episode_started, fingerprint, fix_signature, minimum, fingerprint, fingerprint)).fetchone()
            return row is not None

    def sre_metrics(self, interval_minutes):
        with self._pool.connection() as conn:
            return conn.execute("""
                WITH reviews AS (
                    SELECT avg((decision = 'approve')::int) AS approval_rate,
                           avg((decision = 'reject')::int) AS rejection_rate
                    FROM hitl_audit WHERE decision IN ('approve', 'reject')
                ), verification AS (
                    SELECT avg(verified::int) AS verification_success_rate FROM verification_outcomes
                ), episodes AS (
                    SELECT f.*, v.first_fix, COALESCE(v.auto_resolved, false) AS auto_resolved,
                           a.approved_at
                    FROM finding_state f
                    LEFT JOIN LATERAL (
                        SELECT min(ts) AS first_fix, bool_or(verified AND automatic) AS auto_resolved
                        FROM verification_outcomes WHERE fingerprint = f.fingerprint AND episode_started = f.first_seen
                    ) v ON true
                    LEFT JOIN LATERAL (
                        SELECT min(ts) AS approved_at FROM hitl_audit
                        WHERE decision IN ('approve', 'approval-recorded')
                          AND governance ->> 'fingerprint' = f.fingerprint AND ts >= f.first_seen
                          AND (f.resolved_at IS NULL OR ts <= f.resolved_at)
                    ) a ON true
                ), findings AS (
                    SELECT avg(extract(epoch FROM (LEAST(first_acked_at, approved_at) - first_seen))) AS mtta_seconds,
                           avg(extract(epoch FROM (resolved_at - first_seen))) AS mttr_seconds,
                           avg(auto_resolved::int) FILTER (WHERE resolved_at IS NOT NULL) AS auto_resolve_rate,
                           avg((acked_as_noise OR (resolved_at IS NOT NULL
                                AND resolved_at <= first_seen + make_interval(mins => %s)
                                AND first_fix IS NULL AND approved_at IS NULL))::int) AS false_positive_rate
                    FROM episodes
                )
                SELECT * FROM reviews CROSS JOIN verification CROSS JOIN findings
            """, (interval_minutes,)).fetchone()


def init_persistence(database_url: str = "") -> tuple[Any, Any, Any]:
    """Build ``(checkpointer, store, database)``.

    Falls back to in-memory implementations when no DSN is configured or the
    database cannot be reached, so the CLI and a degraded cluster both still work.
    """
    from langgraph.checkpoint.memory import MemorySaver
    from langgraph.store.memory import InMemoryStore

    if not database_url:
        log.warning(
            "DATABASE_URL not set — using in-memory checkpointer/store. Pending HITL "
            "approvals and monitoring finding-state will NOT survive a restart."
        )
        return MemorySaver(), InMemoryStore(), NullDatabase()

    pool = None
    try:
        from psycopg.rows import dict_row
        from psycopg_pool import ConnectionPool
        from langgraph.checkpoint.postgres import PostgresSaver
        from langgraph.store.postgres import PostgresStore

        pool = ConnectionPool(
            conninfo=database_url,
            min_size=1,
            max_size=10,
            open=True,
            # PostgresSaver requires both of these on every connection.
            kwargs={"autocommit": True, "row_factory": dict_row},
        )

        checkpointer = PostgresSaver(pool)
        checkpointer.setup()

        store = PostgresStore(pool)
        store.setup()

        db = PostgresDatabase(pool)
        db.setup()

        log.info("Persistence ready (postgres)")
        return checkpointer, store, db
    except Exception:
        log.exception(
            "Postgres unavailable — DEGRADED: falling back to in-memory state. "
            "HITL approvals will not survive a restart and no audit trail is being written."
        )
        # An opened-but-unusable pool keeps background worker threads retrying
        # the dead DSN for the life of the process. Close it before degrading.
        if pool is not None:
            try:
                pool.close()
            except Exception:
                log.debug("Failed to close half-open pool", exc_info=True)
        return MemorySaver(), InMemoryStore(), NullDatabase()
