"""Incident Management with deduplication, hysteresis streaks, cooldowns, and SQLite persistence."""

from __future__ import annotations

import json
import uuid
from datetime import datetime, timezone
from typing import Any

from app import config, database
from app.diagnostics.rca import RootCauseFinding
from app.diagnostics.recommender import RecommendationEngine
from app.observability.metrics_registry import registry
from app.storage.sqlite_store import utc_iso

VALID_STATUSES = frozenset({"detected", "investigating", "degraded", "resolved"})


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _utc_iso(dt: datetime | None = None) -> str:
    return utc_iso(dt)


def _parse_iso(ts: str | None) -> datetime | None:
    if not ts:
        return None
    try:
        dt = datetime.fromisoformat(str(ts).replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt
    except Exception:
        return None


_SEVERITY_RANK = {"info": 1, "warning": 2, "critical": 3}


class IncidentManager:
    """Prevents alert storms via deduplication keys, trigger/recovery hysteresis, and cooldowns."""

    def __init__(
        self,
        trigger_streak: int | None = None,
        recovery_streak: int | None = None,
        cooldown_s: int | None = None,
    ) -> None:
        self.trigger_streak = max(
            1, int(trigger_streak if trigger_streak is not None else config.INCIDENT_TRIGGER_STREAK)
        )
        self.recovery_streak = max(
            1, int(recovery_streak if recovery_streak is not None else config.INCIDENT_RECOVERY_STREAK)
        )
        self.cooldown_s = max(
            0, int(cooldown_s if cooldown_s is not None else config.INCIDENT_COOLDOWN_S)
        )
        self._recommender = RecommendationEngine()
        # In-memory streak & cooldown state indexed by dedup_key = f"{component}|{cause}"
        self._bad_streaks: dict[str, int] = {}
        self._clean_streaks: dict[str, int] = {}
        self._last_resolved_at: dict[str, datetime] = {}

    def _dedup_key(self, component: str, cause: str) -> str:
        return f"{component}|{cause}"

    def _get_open_incident(self, dedup_key: str) -> dict[str, Any] | None:
        with database.get_connection() as conn:
            row = conn.execute(
                """
                SELECT * FROM incidents
                WHERE dedup_key = ? AND status != 'resolved'
                ORDER BY first_seen_at DESC
                LIMIT 1
                """,
                (dedup_key,),
            ).fetchone()
        return dict(row) if row else None

    def _open_incidents_all(self) -> list[dict[str, Any]]:
        with database.get_connection() as conn:
            rows = conn.execute(
                "SELECT * FROM incidents WHERE status != 'resolved'"
            ).fetchall()
        return [dict(r) for r in rows]

    def process_findings(self, findings: list[RootCauseFinding]) -> list[dict[str, Any]]:
        """Update incident state from current evaluation findings and return active incidents."""
        now = _utc_now()
        now_iso = _utc_iso(now)
        active_keys: dict[str, RootCauseFinding] = {}
        for f in findings:
            dkey = self._dedup_key(f.component, f.cause)
            existing_f = active_keys.get(dkey)
            if existing_f is None or _SEVERITY_RANK.get(f.severity, 0) > _SEVERITY_RANK.get(existing_f.severity, 0):
                active_keys[dkey] = f

        with database.get_connection() as conn:
            # 1. Handle detected findings (deduplicate open or satisfy hysteresis/cooldown to open new)
            for dkey, f in active_keys.items():
                self._clean_streaks[dkey] = 0
                streak = self._bad_streaks.get(dkey, 0) + 1
                self._bad_streaks[dkey] = streak

                open_inc = self._get_open_incident(dkey)
                rec = self._recommender.recommend(f)

                if open_inc is not None:
                    # Deduplicate & escalate/transition status cleanly
                    merged_sessions = sorted(
                        set(json.loads(open_inc.get("affected_sessions_json") or "[]"))
                        | set(f.affected_sessions)
                    )
                    prev_sev = str(open_inc.get("severity") or "warning")
                    new_sev = (
                        f.severity
                        if _SEVERITY_RANK.get(f.severity, 0) >= _SEVERITY_RANK.get(prev_sev, 0)
                        else prev_sev
                    )
                    cur_status = str(open_inc.get("status") or "detected")
                    new_status = (
                        "degraded"
                        if new_sev == "critical" and cur_status in ("detected", "investigating")
                        else cur_status
                    )
                    conn.execute(
                        """
                        UPDATE incidents SET
                            last_seen_at = ?,
                            status = ?,
                            severity = ?,
                            affected_sessions_json = ?,
                            evidence_json = ?,
                            alternative_causes_json = ?,
                            confidence = ?,
                            recommended_action = ?,
                            auto_remediation_safe = ?
                        WHERE incident_id = ?
                        """,
                        (
                            now_iso,
                            new_status,
                            new_sev,
                            json.dumps(merged_sessions),
                            json.dumps(f.evidence),
                            json.dumps(f.alternative_explanations),
                            round(f.confidence, 3),
                            rec["recommended_action"],
                            1 if rec["auto_remediation_safe"] else 0,
                            open_inc["incident_id"],
                        ),
                    )
                    continue

                # Check cooldown after prior resolution (unless immediate critical infrastructure outage)
                last_res = self._last_resolved_at.get(dkey)
                if last_res is not None and (now - last_res).total_seconds() < self.cooldown_s:
                    if f.severity != "critical":
                        continue

                # Hysteresis: require configured consecutive observations before opening
                needed = 1 if (f.severity == "critical" and f.cause in ("origin", "mediamtx", "coturn")) else self.trigger_streak
                if streak < needed:
                    continue

                inc_id = f"inc-{uuid.uuid4().hex[:10]}"
                init_status = "degraded" if f.severity == "critical" else "detected"
                conn.execute(
                    """
                    INSERT INTO incidents (
                        incident_id, dedup_key, first_seen_at, last_seen_at,
                        recovered_at, status, severity, component,
                        affected_sessions_json, probable_root_cause,
                        evidence_json, alternative_causes_json, confidence,
                        recommended_action, auto_remediation_safe
                    ) VALUES (?, ?, ?, ?, NULL, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        inc_id,
                        dkey,
                        now_iso,
                        now_iso,
                        init_status,
                        f.severity,
                        f.component,
                        json.dumps(sorted(set(f.affected_sessions))),
                        f.cause,
                        json.dumps(f.evidence),
                        json.dumps(f.alternative_explanations),
                        round(f.confidence, 3),
                        rec["recommended_action"],
                        1 if rec["auto_remediation_safe"] else 0,
                    ),
                )
                registry.inc(
                    "edgestream_incidents_total",
                    "Total deduplicated incidents opened",
                    labels={"cause": f.cause, "severity": f.severity},
                )

            # 2. Recover open incidents whose findings have cleared for recovery_streak ticks
            open_all = conn.execute("SELECT * FROM incidents WHERE status != 'resolved'").fetchall()
            for row in open_all:
                dkey = str(row["dedup_key"])
                if dkey in active_keys:
                    continue
                self._bad_streaks[dkey] = 0
                c_streak = self._clean_streaks.get(dkey, 0) + 1
                self._clean_streaks[dkey] = c_streak
                if c_streak >= self.recovery_streak:
                    conn.execute(
                        """
                        UPDATE incidents SET
                            status = 'resolved',
                            recovered_at = ?,
                            last_seen_at = ?
                        WHERE incident_id = ?
                        """,
                        (now_iso, now_iso, row["incident_id"]),
                    )
                    self._last_resolved_at[dkey] = now
                    self._clean_streaks[dkey] = 0

        open_rows = self._open_incidents_all()
        registry.set_gauge("edgestream_incidents_open", "Currently open incidents", float(len(open_rows)))
        return open_rows

    def reset_for_tests(
        self,
        trigger_streak: int | None = None,
        recovery_streak: int | None = None,
        cooldown_s: int | None = None,
    ) -> None:
        if trigger_streak is not None:
            self.trigger_streak = max(1, int(trigger_streak))
        if recovery_streak is not None:
            self.recovery_streak = max(1, int(recovery_streak))
        if cooldown_s is not None:
            self.cooldown_s = max(0, int(cooldown_s))
        self._bad_streaks.clear()
        self._clean_streaks.clear()
        self._last_resolved_at.clear()

    def transition_status(
        self, incident_id: str, new_status: str, action_note: str | None = None
    ) -> dict[str, Any] | None:
        st = (new_status or "").strip().lower()
        if st not in VALID_STATUSES:
            raise ValueError(f"Unsupported incident status: {new_status}")
        now = _utc_now()
        now_iso = _utc_iso(now)
        with database.get_connection() as conn:
            row = conn.execute(
                "SELECT * FROM incidents WHERE incident_id = ?", (incident_id,)
            ).fetchone()
            if not row:
                return None
            rec_at = now_iso if st == "resolved" else None
            ev = json.loads(row["evidence_json"] or "[]")
            if action_note:
                ev.append(f"[operator @ {now_iso}] {action_note}")
            conn.execute(
                """
                UPDATE incidents
                SET status = ?,
                    recovered_at = CASE WHEN ? IS NOT NULL THEN ? ELSE recovered_at END,
                    last_seen_at = ?,
                    evidence_json = ?
                WHERE incident_id = ?
                """,
                (st, rec_at, rec_at, now_iso, json.dumps(ev), incident_id),
            )
            updated = conn.execute(
                "SELECT * FROM incidents WHERE incident_id = ?", (incident_id,)
            ).fetchone()
        if st == "resolved" and updated:
            self._last_resolved_at[str(updated["dedup_key"])] = now
        if not updated:
            return None
        d = dict(updated)
        d["affected_sessions"] = json.loads(d.pop("affected_sessions_json", None) or "[]")
        d["evidence"] = json.loads(d.pop("evidence_json", None) or "[]")
        d["alternative_causes"] = json.loads(d.pop("alternative_causes_json", None) or "[]")
        d["auto_remediation_safe"] = bool(d.get("auto_remediation_safe"))
        return d
