"""
labeler.py — Creates training labels from collected playback events.

Label definition:
  For each observation at time T in session S:
    Look at all events in session S from T+epsilon to T+LOOKAHEAD_SECONDS.
    If any of those events has is_buffering=True → label = 1 (buffering will occur).
    Otherwise → label = 0 (no buffering in the look-ahead window).

This labeling MUST be done only for training data, NOT at inference time.
At inference time we predict BEFORE we know whether buffering will occur.

Data leakage note:
  The label (future buffering) must never become an input feature.
  Only the features in FEATURE_NAMES are used for prediction.
"""
import sqlite3
import pandas as pd
from app.config import DB_PATH, LOOKAHEAD_SECONDS


def label_events_from_db() -> pd.DataFrame:
    """
    Load all playback events from the DB, compute features, and attach labels.
    Returns a DataFrame ready for train/test split and model training.
    """
    conn = sqlite3.connect(str(DB_PATH))
    cols = {
        r[1] for r in conn.execute("PRAGMA table_info(playback_events)").fetchall()
    }
    where_clause = (
        "WHERE COALESCE(stream_mode, 'vod') != 'live-webrtc'"
        if "stream_mode" in cols
        else ""
    )
    df = pd.read_sql_query(
        f"""
        SELECT
            session_id,
            recorded_at,
            playback_time_s,
            buffer_s,
            bitrate_kbps,
            dl_speed_kbps,
            dl_time_ms,
            is_buffering,
            quality_level
        FROM playback_events
        {where_clause}
        ORDER BY session_id, recorded_at
        """,
        conn,
    )
    conn.close()

    if df.empty:
        return df

    # SQLite's datetime('now') uses ``YYYY-MM-DD HH:MM:SS``, while browser
    # telemetry and the synthetic-data helper use ISO-8601 timestamps.  Pandas
    # 2.x infers one format for the whole column by default, so mixed valid
    # formats would otherwise make training fail.  Normalise every timestamp
    # to UTC before calculating the look-ahead window.
    df["recorded_at"] = pd.to_datetime(
        df["recorded_at"], format="mixed", utc=True, errors="coerce"
    )
    df = df.dropna(subset=["recorded_at"])

    # ── Compute buffer_trend per session ──────────────────────────────────────
    df = df.sort_values(["session_id", "recorded_at"])
    df["buffer_trend"] = (
        df.groupby("session_id")["buffer_s"]
        .diff()
        .fillna(0)
    )

    # ── Attach look-ahead label ───────────────────────────────────────────────
    labels = []
    for _, row in df.iterrows():
        t_start = row["recorded_at"]
        t_end   = t_start + pd.Timedelta(seconds=LOOKAHEAD_SECONDS)

        future = df[
            (df["session_id"] == row["session_id"]) &
            (df["recorded_at"] > t_start) &
            (df["recorded_at"] <= t_end)
        ]

        labels.append(1 if future["is_buffering"].any() else 0)

    df["label"] = labels
    return df
