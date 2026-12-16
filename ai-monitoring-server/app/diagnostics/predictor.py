"""Subsystem 3 & Section H: Predictive Failure Detection and Model Governance.

Maintains separate prediction tasks:
  1. vod_buffering     (existing trained ML artifact under app/prediction/)
  2. live_webrtc_risk  (live WebRTC freeze / transport fallback / degradation risk)
  3. root_cause        (deterministic/statistical root-cause task tracking)

Never reports an unvalidated heuristic risk score as a calibrated probability.
"""

from __future__ import annotations

import json
import math
import time
import uuid
from collections import deque
from datetime import datetime, timezone
from typing import Any

from app import database
from app.observability.metrics_registry import compute_percentiles, registry
from app.prediction import features as vod_features
from app.prediction import model as vod_model
from app.storage.sqlite_store import utc_iso


def _utc_iso() -> str:
    return utc_iso()


def _safe_float(v: Any) -> float | None:
    if v is None or isinstance(v, bool):
        return None
    try:
        f = float(v)
        return f if math.isfinite(f) else None
    except (TypeError, ValueError):
        return None


def _compute_pr_auc(y_true: list[int], y_score: list[float]) -> float | None:
    """Compute trapezoidal Precision-Recall AUC across distinct score thresholds."""
    pos_total = sum(y_true)
    if not y_true or pos_total == 0:
        return None
    pairs = sorted(zip(y_score, y_true), key=lambda x: x[0], reverse=True)
    tp = 0
    fp = 0
    points: list[tuple[float, float]] = [(0.0, 1.0)]
    for _, label in pairs:
        if label == 1:
            tp += 1
        else:
            fp += 1
        rec = tp / pos_total
        prec = tp / max(1, tp + fp)
        points.append((rec, prec))
    auc = 0.0
    for i in range(1, len(points)):
        r0, p0 = points[i - 1]
        r1, p1 = points[i]
        auc += max(0.0, r1 - r0) * ((p0 + p1) / 2.0)
    return round(min(1.0, max(0.0, auc)), 4)


def _compute_ece(y_true: list[int], y_score: list[float], bins: int = 5) -> float | None:
    """Expected Calibration Error across [0, 1] probability bins."""
    n = len(y_true)
    if n < 10:
        return None
    ece = 0.0
    step = 1.0 / bins
    for b in range(bins):
        lo = b * step
        hi = (b + 1) * step + (1e-9 if b == bins - 1 else 0.0)
        idx = [i for i, s in enumerate(y_score) if lo <= s < hi]
        if not idx:
            continue
        avg_conf = sum(y_score[i] for i in idx) / len(idx)
        avg_acc = sum(y_true[i] for i in idx) / len(idx)
        ece += (len(idx) / n) * abs(avg_acc - avg_conf)
    return round(ece, 4)


def _compute_psi(expected: list[float], actual: list[float], bins: int = 5) -> float | None:
    """Population Stability Index (PSI) between reference distribution and recent window."""
    if len(expected) < 15 or len(actual) < 15:
        return None
    lo = min(min(expected), min(actual))
    hi = max(max(expected), max(actual))
    if hi <= lo:
        return 0.0
    width = (hi - lo) / bins
    psi = 0.0
    eps = 1e-4
    n_exp = len(expected)
    n_act = len(actual)
    for b in range(bins):
        b_lo = lo + b * width
        b_hi = hi + 1e-9 if b == bins - 1 else lo + (b + 1) * width
        p = max(eps, sum(1 for x in expected if b_lo <= x < b_hi) / n_exp)
        q = max(eps, sum(1 for x in actual if b_lo <= x < b_hi) / n_act)
        psi += (q - p) * math.log(q / p)
    return round(psi, 4)


class PredictiveMonitor:
    """Predicts impending freezes, fallback likelihood, and tracks empirical model governance."""

    LIVE_MODEL_VERSION = "live-webrtc-risk-2.0.0"

    def __init__(self) -> None:
        self._last_logged: dict[str, float] = {}
        self._ref_rtt: deque[float] = deque(maxlen=250)
        self._cur_rtt: deque[float] = deque(maxlen=120)
        self._ref_loss: deque[float] = deque(maxlen=250)
        self._cur_loss: deque[float] = deque(maxlen=120)
        self._latencies_ms: deque[float] = deque(maxlen=400)
        self._cal_cache: dict[str, tuple[float, bool]] = {}

    def predict_live_webrtc_risk(
        self,
        viewer_sample: dict[str, Any],
        host_sample: dict[str, Any] | None = None,
        mediamtx_sample: dict[str, Any] | None = None,
        record_audit: bool = False,
    ) -> dict[str, Any]:
        """Predict risk of impending video freeze, connection degradation, and transport fallback."""
        t0 = time.perf_counter()
        loss = _safe_float(viewer_sample.get("packet_loss_pct"))
        rtt = _safe_float(viewer_sample.get("rtt_ms"))
        jitter = _safe_float(viewer_sample.get("jitter_ms"))
        jb = _safe_float(viewer_sample.get("jitter_buffer_delay_ms"))
        fps = _safe_float(viewer_sample.get("fps"))
        dropped = _safe_float(viewer_sample.get("dropped_frames_delta")) or 0.0
        freezes = _safe_float(viewer_sample.get("freeze_count_delta")) or 0.0
        nacks = _safe_float(viewer_sample.get("nack_delta")) or 0.0
        avail_bw = _safe_float(viewer_sample.get("available_bw_kbps"))
        bitrate = _safe_float(viewer_sample.get("bitrate_kbps"))

        if rtt is not None:
            if len(self._ref_rtt) < 120:
                self._ref_rtt.append(rtt)
            else:
                self._cur_rtt.append(rtt)
        if loss is not None:
            if len(self._ref_loss) < 120:
                self._ref_loss.append(loss)
            else:
                self._cur_loss.append(loss)

        score = 0.04
        drivers: list[str] = []
        if loss is not None and loss > 0:
            score += min(0.35, loss * 0.06)
            if loss >= 2.0:
                drivers.append(f"loss={loss:.1f}%")
        if rtt is not None and rtt > 80:
            score += min(0.25, ((rtt - 80.0) / 300.0) * 0.25)
            if rtt >= 180:
                drivers.append(f"rtt={rtt:.0f}ms")
        if jitter is not None and jitter > 15:
            score += min(0.18, ((jitter - 15.0) / 60.0) * 0.18)
        if jb is not None and jb > 120:
            score += min(0.22, ((jb - 120.0) / 350.0) * 0.22)
            if jb >= 180:
                drivers.append(f"jitter_buffer={jb:.0f}ms")
        if dropped >= 3 or freezes >= 1:
            score += min(0.28, dropped * 0.03 + freezes * 0.2)
            drivers.append(f"drops={int(dropped)} freezes={int(freezes)}")
        if fps is not None and 0 < fps < 18:
            score += min(0.2, ((18.0 - fps) / 18.0) * 0.2)
        if nacks >= 15:
            score += min(0.15, (nacks / 100.0) * 0.15)
        if avail_bw is not None and bitrate is not None and avail_bw > 0 and bitrate > avail_bw * 0.9:
            score += 0.12
            drivers.append("low_bw_headroom")

        host_overload = False
        if host_sample:
            cpu = _safe_float(host_sample.get("cpu_pct")) or 0.0
            ram = _safe_float(host_sample.get("ram_pct")) or 0.0
            if cpu >= 85.0 or ram >= 90.0:
                host_overload = True
                score = min(1.0, score + 0.18)
                drivers.append(f"host_saturation(cpu={cpu:.0f}%)")
        if mediamtx_sample and not mediamtx_sample.get("reachable", True):
            host_overload = True
            score = max(score, 0.92)
            drivers.append("mediamtx_unreachable")

        risk = round(max(0.0, min(1.0, score)), 4)
        impending_freeze = bool(risk >= 0.58)
        likely_fallback = bool(
            (loss is not None and loss >= 4.0)
            or str(viewer_sample.get("connection_state") or "").lower() in ("failed", "disconnected")
            or risk >= 0.72
        )

        latency_ms = round((time.perf_counter() - t0) * 1000.0, 3)
        self._latencies_ms.append(latency_ms)
        registry.observe(
            "edgestream_prediction_latency_ms",
            "Prediction latency in ms",
            latency_ms,
            {"task": "live_webrtc_risk"},
        )

        # Calibrated only if empirical evaluation passes N>=30 & ECE < 0.08
        calibrated = self._is_task_calibrated("live_webrtc_risk")

        sid = str(viewer_sample.get("session_id") or "")
        if record_audit and sid:
            now_mono = time.monotonic()
            if (now_mono - self._last_logged.get(sid, 0.0)) >= 5.0:
                self._last_logged[sid] = now_mono
                self.record_prediction(
                    session_id=sid,
                    task="live_webrtc_risk",
                    model_version=self.LIVE_MODEL_VERSION,
                    risk_score=risk,
                    calibrated=calibrated,
                    predicted_label=1 if impending_freeze else 0,
                    diagnosed_cause=str(viewer_sample.get("diagnosis_code") or ""),
                    latency_ms=latency_ms,
                    features={
                        "packet_loss_pct": loss,
                        "rtt_ms": rtt,
                        "jitter_ms": jitter,
                        "jitter_buffer_delay_ms": jb,
                        "fps": fps,
                        "dropped_frames_delta": dropped,
                    },
                )

        return {
            "task": "live_webrtc_risk",
            "model_version": self.LIVE_MODEL_VERSION,
            "risk_score": risk,
            "calibrated": calibrated,
            "probability_label": "calibrated_probability" if calibrated else "uncalibrated_heuristic_risk",
            "impending_freeze": impending_freeze,
            "likely_fallback": likely_fallback,
            "server_overload_risk": host_overload,
            "drivers": drivers,
            "latency_ms": latency_ms,
        }

    def predict_vod_buffering(
        self,
        session_id: str,
        sample: dict[str, Any],
        record_audit: bool = False,
    ) -> dict[str, Any]:
        """Predict VOD segment buffering risk cleanly isolated from Live WebRTC risk."""
        t0 = time.perf_counter()
        feat_dict = vod_features.extract_features(session_id, sample)
        pred_label, risk_score, source = vod_model.predict(feat_dict)
        info = vod_model.get_model_info()
        model_ver = str(info.get("model_version") or source or "vod-heuristic")
        latency_ms = round((time.perf_counter() - t0) * 1000.0, 3)
        self._latencies_ms.append(latency_ms)
        registry.observe("edgestream_prediction_latency_ms", "Prediction latency in ms", latency_ms, {"task": "vod_buffering"})
        calibrated = self._is_task_calibrated("vod_buffering")
        if record_audit and session_id:
            self.record_prediction(
                session_id=session_id,
                task="vod_buffering",
                model_version=model_ver,
                risk_score=float(risk_score),
                calibrated=calibrated,
                predicted_label=int(pred_label),
                latency_ms=latency_ms,
                features=feat_dict,
            )
        return {
            "task": "vod_buffering",
            "model_version": model_ver,
            "risk_score": round(float(risk_score), 4),
            "predicted_label": int(pred_label),
            "calibrated": calibrated,
            "latency_ms": latency_ms,
            "source": source,
        }

    def record_prediction(
        self,
        session_id: str,
        task: str,
        model_version: str,
        risk_score: float,
        calibrated: bool,
        predicted_label: int,
        diagnosed_cause: str = "",
        latency_ms: float | None = None,
        features: dict[str, Any] | None = None,
        actual_label: int | None = None,
        actual_cause: str | None = None,
    ) -> str:
        pred_id = f"pred-{uuid.uuid4().hex[:12]}"
        with database.get_connection() as conn:
            conn.execute(
                """
                INSERT INTO model_evaluations (
                    prediction_id, session_id, task, model_version, predicted_at,
                    risk_score, calibrated, predicted_label, actual_label,
                    diagnosed_cause, actual_cause, latency_ms, features_json
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    pred_id,
                    session_id,
                    task,
                    model_version,
                    _utc_iso(),
                    round(float(risk_score), 4),
                    1 if calibrated else 0,
                    int(predicted_label),
                    actual_label,
                    diagnosed_cause or None,
                    actual_cause,
                    latency_ms,
                    json.dumps(features or {}, separators=(",", ":")),
                ),
            )
        return pred_id

    def reconcile_outcomes(self, lookahead_s: int = 12) -> int:
        """Match historical predictions against subsequent ground-truth telemetry outcomes."""
        updated = 0
        with database.get_connection() as conn:
            pending = conn.execute(
                """
                SELECT prediction_id, session_id, task, predicted_at
                FROM model_evaluations
                WHERE actual_label IS NULL
                ORDER BY id DESC
                LIMIT 200
                """
            ).fetchall()
            for row in pending:
                sid = row["session_id"]
                pred_at = row["predicted_at"]
                # Observe subsequent telemetry in the session
                next_rows = conn.execute(
                    """
                    SELECT is_buffering, freeze_count_delta, dropped_frames_delta,
                           connection_state, diagnosis_code, recorded_at
                    FROM telemetry_samples_v2
                    WHERE session_id = ? AND recorded_at > ?
                    ORDER BY id ASC
                    LIMIT 6
                    """,
                    (sid, pred_at),
                ).fetchall()
                if not next_rows:
                    continue
                bad = any(
                    bool(r["is_buffering"])
                    or float(r["freeze_count_delta"] or 0) > 0
                    or float(r["dropped_frames_delta"] or 0) >= 8
                    or str(r["connection_state"] or "").lower() in ("failed", "disconnected")
                    for r in next_rows
                )
                actual_label = 1 if bad else 0
                actual_cause = next(
                    (str(r["diagnosis_code"]) for r in next_rows if r["diagnosis_code"] and r["diagnosis_code"] != "healthy"),
                    "healthy" if not bad else "unknown",
                )
                conn.execute(
                    """
                    UPDATE model_evaluations
                    SET actual_label = ?, actual_cause = ?
                    WHERE prediction_id = ?
                    """,
                    (actual_label, actual_cause, row["prediction_id"]),
                )
                updated += 1
        return updated

    def _is_task_calibrated(self, task: str) -> bool:
        now = time.monotonic()
        cached = self._cal_cache.get(task)
        if cached and (now - cached[0]) < 15.0:
            return cached[1]
        try:
            with database.get_connection() as conn:
                rows = conn.execute(
                    """
                    SELECT risk_score, actual_label FROM model_evaluations
                    WHERE task = ? AND actual_label IS NOT NULL
                    ORDER BY id DESC LIMIT 300
                    """,
                    (task,),
                ).fetchall()
            if len(rows) < 30:
                self._cal_cache[task] = (now, False)
                return False
            y_true = [int(r["actual_label"]) for r in rows]
            y_score = [float(r["risk_score"]) for r in rows]
            ece = _compute_ece(y_true, y_score)
            res = ece is not None and ece < 0.08
            self._cal_cache[task] = (now, res)
            return res
        except Exception:
            return False

    def get_governance_report(self) -> dict[str, Any]:
        """Return empirical per-task classification, calibration, drift, and latency metrics."""
        tasks = ("vod_buffering", "live_webrtc_risk", "root_cause")
        task_reports: dict[str, Any] = {}

        with database.get_connection() as conn:
            for t in tasks:
                total = conn.execute(
                    "SELECT COUNT(*) AS c FROM model_evaluations WHERE task = ?", (t,)
                ).fetchone()["c"]
                rows = conn.execute(
                    """
                    SELECT model_version, risk_score, predicted_label, actual_label,
                           diagnosed_cause, actual_cause, latency_ms, calibrated
                    FROM model_evaluations
                    WHERE task = ? AND actual_label IS NOT NULL
                    ORDER BY id DESC LIMIT 500
                    """,
                    (t,),
                ).fetchall()

                evaluated = len(rows)
                if evaluated == 0:
                    task_reports[t] = {
                        "total_predictions": int(total),
                        "evaluated_predictions": 0,
                        "calibrated": False,
                        "calibration_note": "Insufficient ground-truth outcome pairs for empirical calibration",
                        "precision": None,
                        "recall": None,
                        "f1": None,
                        "pr_auc": None,
                        "fpr": None,
                        "fnr": None,
                        "ece": None,
                        "model_version": self.LIVE_MODEL_VERSION if t == "live_webrtc_risk" else "registry",
                        "latency_ms": compute_percentiles([float(x) for x in self._latencies_ms]),
                    }
                    continue

                tp = sum(1 for r in rows if int(r["predicted_label"]) == 1 and int(r["actual_label"]) == 1)
                fp = sum(1 for r in rows if int(r["predicted_label"]) == 1 and int(r["actual_label"]) == 0)
                fn = sum(1 for r in rows if int(r["predicted_label"]) == 0 and int(r["actual_label"]) == 1)
                tn = sum(1 for r in rows if int(r["predicted_label"]) == 0 and int(r["actual_label"]) == 0)

                precision = round(tp / (tp + fp), 4) if (tp + fp) > 0 else None
                recall = round(tp / (tp + fn), 4) if (tp + fn) > 0 else None
                f1 = (
                    round((2 * precision * recall) / (precision + recall), 4)
                    if precision is not None and recall is not None and (precision + recall) > 0
                    else None
                )
                fpr = round(fp / (fp + tn), 4) if (fp + tn) > 0 else None
                fnr = round(fn / (fn + tp), 4) if (fn + tp) > 0 else None

                y_true = [int(r["actual_label"]) for r in rows]
                y_score = [float(r["risk_score"]) for r in rows]
                pr_auc = _compute_pr_auc(y_true, y_score)
                ece = _compute_ece(y_true, y_score)
                calibrated = bool(evaluated >= 30 and ece is not None and ece < 0.08)
                lat_list = [float(r["latency_ms"]) for r in rows if r["latency_ms"] is not None]

                task_reports[t] = {
                    "total_predictions": int(total),
                    "evaluated_predictions": evaluated,
                    "tp": tp,
                    "fp": fp,
                    "fn": fn,
                    "tn": tn,
                    "precision": precision,
                    "recall": recall,
                    "f1": f1,
                    "pr_auc": pr_auc,
                    "fpr": fpr,
                    "fnr": fnr,
                    "ece": ece,
                    "calibrated": calibrated,
                    "calibration_note": (
                        "Empirically validated"
                        if calibrated
                        else "Not yet calibrated on sufficient ground-truth outcomes (N<30 or ECE>=0.08)"
                    ),
                    "model_version": rows[0]["model_version"],
                    "latency_ms": compute_percentiles(lat_list),
                }

        drift = {
            "rtt_ms_psi": _compute_psi(list(self._ref_rtt), list(self._cur_rtt)),
            "packet_loss_pct_psi": _compute_psi(list(self._ref_loss), list(self._cur_loss)),
            "drift_alert": any(
                (psi is not None and psi >= 0.25)
                for psi in (
                    _compute_psi(list(self._ref_rtt), list(self._cur_rtt)),
                    _compute_psi(list(self._ref_loss), list(self._cur_loss)),
                )
            ),
        }

        return {
            "tasks": task_reports,
            "feature_drift": drift,
            "generated_at": _utc_iso(),
        }
