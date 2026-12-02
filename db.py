#!/usr/bin/env python3
"""
Local SQLite storage layer for Garmin Connect Personal API data (data/garmin.db).
Tables:
  - daily_metrics: daily RHR, min/max HR, steps, stress, nightly HRV summaries & baselines, raw JSON backups
  - intraday_hr: 2-minute heart rate readings (UTC epoch ms, bpm)
  - intraday_hrv: 5-minute overnight HRV readings (UTC epoch ms, ms)
  - intraday_days_fetched: tracks which dates have already been fetched/backed up
  - sleep_sessions: nightly sleep duration, stages, bedtime/wake time, sleep score, stress, HR, SpO2, resp, raw JSON
  - activities: workouts with distance, duration, speed, HR, training load, TE, power, HR zones 1-5, raw JSON
  - sync_state: tracks last incremental sync timestamps
"""

from __future__ import annotations

import json
import math
import sqlite3
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any

BASE_DIR = Path(__file__).resolve().parent
DATA_DIR = BASE_DIR / "data"
DB_PATH = DATA_DIR / "garmin.db"


def get_connection(db_path: Path = DB_PATH) -> sqlite3.Connection:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(db_path), timeout=30.0)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL;")
    conn.execute("PRAGMA synchronous=NORMAL;")
    conn.execute("PRAGMA foreign_keys=ON;")
    return conn


def init_db(db_path: Path = DB_PATH) -> None:
    with get_connection(db_path) as conn:
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS daily_metrics (
                date TEXT PRIMARY KEY,
                rhr INTEGER,
                min_hr INTEGER,
                max_hr INTEGER,
                steps INTEGER,
                stress_avg INTEGER,
                hrv_avg INTEGER,
                hrv_weekly INTEGER,
                hrv_5min_high INTEGER,
                hrv_status TEXT,
                hrv_base_low_upper INTEGER,
                hrv_base_bal_low INTEGER,
                hrv_base_bal_high INTEGER,
                daily_raw_json TEXT,
                hrv_raw_json TEXT,
                updated_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS intraday_hr (
                ts_ms INTEGER PRIMARY KEY,
                date TEXT NOT NULL,
                bpm INTEGER NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_intraday_hr_date ON intraday_hr(date);

            CREATE TABLE IF NOT EXISTS intraday_hrv (
                ts_ms INTEGER PRIMARY KEY,
                date TEXT NOT NULL,
                local_time TEXT,
                hrv_ms INTEGER NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_intraday_hrv_date ON intraday_hrv(date);

            CREATE TABLE IF NOT EXISTS intraday_days_fetched (
                date TEXT PRIMARY KEY,
                hr_count INTEGER NOT NULL DEFAULT 0,
                hrv_count INTEGER NOT NULL DEFAULT 0,
                hr_meta_json TEXT,
                hrv_meta_json TEXT,
                fetched_at TEXT NOT NULL,
                is_complete INTEGER NOT NULL DEFAULT 0
            );

            CREATE TABLE IF NOT EXISTS sleep_sessions (
                date TEXT PRIMARY KEY,
                sleep_seconds INTEGER,
                deep_seconds INTEGER,
                light_seconds INTEGER,
                rem_seconds INTEGER,
                awake_seconds INTEGER,
                nap_seconds INTEGER,
                start_ts_local INTEGER,
                end_ts_local INTEGER,
                bedtime_hour REAL,
                wake_hour REAL,
                midpoint_hour REAL,
                sleep_score INTEGER,
                score_qualifier TEXT,
                avg_hr REAL,
                avg_stress REAL,
                avg_resp REAL,
                avg_spo2 REAL,
                lowest_spo2 INTEGER,
                awake_count INTEGER,
                sleep_need_min INTEGER,
                raw_json TEXT,
                updated_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS activities (
                activity_id INTEGER PRIMARY KEY,
                date TEXT NOT NULL,
                start_time_local TEXT,
                start_ts_ms INTEGER,
                name TEXT,
                sport_type TEXT,
                distance_m REAL,
                duration_s REAL,
                moving_duration_s REAL,
                elevation_gain_m REAL,
                avg_speed REAL,
                max_speed REAL,
                avg_gap_speed REAL,
                avg_hr REAL,
                max_hr REAL,
                calories REAL,
                training_load REAL,
                aerobic_te REAL,
                anaerobic_te REAL,
                te_label TEXT,
                avg_power REAL,
                norm_power REAL,
                avg_cadence REAL,
                avg_stride_len REAL,
                hr_z1 REAL,
                hr_z2 REAL,
                hr_z3 REAL,
                hr_z4 REAL,
                hr_z5 REAL,
                vo2max REAL,
                diff_body_battery INTEGER,
                raw_json TEXT,
                updated_at TEXT NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_activities_date ON activities(date);
            CREATE INDEX IF NOT EXISTS idx_activities_sport ON activities(sport_type);

            CREATE TABLE IF NOT EXISTS sync_state (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL
            );
            """
        )


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _pos_int(val: Any) -> int | None:
    if val is None:
        return None
    try:
        iv = int(round(float(val)))
        return iv if iv > 0 else None
    except (TypeError, ValueError):
        return None


def _nonneg_int(val: Any) -> int | None:
    if val is None:
        return None
    try:
        iv = int(round(float(val)))
        return iv if iv >= 0 else None
    except (TypeError, ValueError):
        return None


def _opt_float(val: Any, positive_only: bool = False) -> float | None:
    if val is None:
        return None
    try:
        fv = float(val)
        if math.isnan(fv) or math.isinf(fv):
            return None
        if positive_only and fv <= 0:
            return None
        return fv
    except (TypeError, ValueError):
        return None


def _local_epoch_ms_to_clock_hour(ts_local_ms: int | None, is_bedtime: bool = False) -> float | None:
    """
    Garmin stores *TimestampLocal as epoch ms shifted by local UTC offset,
    so reading it as UTC yields exact local wall-clock hour/minute.
    For circadian plotting on a continuous evening->morning axis:
      - Bedtimes after midnight (00:00..11:59) are represented as 24.0..35.99
      - Wake times are represented on the same continuous axis (24.0 + hour if < 16:00, etc.)
    Wait: simpler & cleaner: return standard 0..24 clock hour here, and compute continuous
    bedtime (relative to noon: e.g. 22:30 = 22.5, 00:45 = 24.75) and wake (e.g. 06:45 = 30.75)
    directly from the sleep timestamps!
    """
    if ts_local_ms is None:
        return None
    try:
        dt = datetime.fromtimestamp(ts_local_ms / 1000.0, tz=timezone.utc)
        h = dt.hour + dt.minute / 60.0 + dt.second / 3600.0
        if is_bedtime and h < 14.0:
            h += 24.0
        return round(h, 3)
    except Exception:
        return None


# ---------------------------------------------------------------------------
# Upserts
# ---------------------------------------------------------------------------


def upsert_daily_summaries(items: list[dict[str, Any]], db_path: Path = DB_PATH) -> int:
    if not items:
        return 0
    now = _now_iso()
    rows = []
    for ds in items:
        d = ds.get("calendarDate")
        if not d:
            continue
        hr = ds.get("heartRate") or {}
        movement = ds.get("movement") or {}
        steps_obj = movement.get("steps") or {}
        stress = ds.get("stress") or {}
        rows.append(
            (
                d,
                _pos_int(hr.get("restingValue")),
                _pos_int(hr.get("minValue")),
                _pos_int(hr.get("maxValue")),
                _pos_int(steps_obj.get("value")),
                _pos_int(stress.get("avgLevel")),
                json.dumps(ds),
                now,
            )
        )

    with get_connection(db_path) as conn:
        conn.executemany(
            """
            INSERT INTO daily_metrics (
                date, rhr, min_hr, max_hr, steps, stress_avg, daily_raw_json, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(date) DO UPDATE SET
                rhr = COALESCE(excluded.rhr, daily_metrics.rhr),
                min_hr = COALESCE(excluded.min_hr, daily_metrics.min_hr),
                max_hr = COALESCE(excluded.max_hr, daily_metrics.max_hr),
                steps = COALESCE(excluded.steps, daily_metrics.steps),
                stress_avg = COALESCE(excluded.stress_avg, daily_metrics.stress_avg),
                daily_raw_json = excluded.daily_raw_json,
                updated_at = excluded.updated_at
            """,
            rows,
        )
    return len(rows)


def upsert_hrv_summaries(items: list[dict[str, Any]], db_path: Path = DB_PATH) -> int:
    if not items:
        return 0
    now = _now_iso()
    rows = []
    for hs in items:
        d = hs.get("calendarDate")
        if not d:
            continue
        baseline = hs.get("baseline") or {}
        rows.append(
            (
                d,
                _pos_int(hs.get("lastNightAvg")),
                _pos_int(hs.get("weeklyAvg")),
                _pos_int(hs.get("lastNight5MinHigh")),
                hs.get("status"),
                _pos_int(baseline.get("lowUpper")),
                _pos_int(baseline.get("balancedLow")),
                _pos_int(baseline.get("balancedUpper")),
                json.dumps(hs),
                now,
            )
        )

    with get_connection(db_path) as conn:
        conn.executemany(
            """
            INSERT INTO daily_metrics (
                date, hrv_avg, hrv_weekly, hrv_5min_high, hrv_status,
                hrv_base_low_upper, hrv_base_bal_low, hrv_base_bal_high,
                hrv_raw_json, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(date) DO UPDATE SET
                hrv_avg = COALESCE(excluded.hrv_avg, daily_metrics.hrv_avg),
                hrv_weekly = COALESCE(excluded.hrv_weekly, daily_metrics.hrv_weekly),
                hrv_5min_high = COALESCE(excluded.hrv_5min_high, daily_metrics.hrv_5min_high),
                hrv_status = COALESCE(excluded.hrv_status, daily_metrics.hrv_status),
                hrv_base_low_upper = COALESCE(excluded.hrv_base_low_upper, daily_metrics.hrv_base_low_upper),
                hrv_base_bal_low = COALESCE(excluded.hrv_base_bal_low, daily_metrics.hrv_base_bal_low),
                hrv_base_bal_high = COALESCE(excluded.hrv_base_bal_high, daily_metrics.hrv_base_bal_high),
                hrv_raw_json = excluded.hrv_raw_json,
                updated_at = excluded.updated_at
            """,
            rows,
        )
    return len(rows)


def upsert_sleep_sessions(items: list[dict[str, Any]], db_path: Path = DB_PATH) -> int:
    if not items:
        return 0
    now = _now_iso()
    rows = []
    for s in items:
        d = s.get("calendarDate")
        if not d:
            continue
        sleep_sec = _pos_int(s.get("sleepTimeSeconds"))
        if sleep_sec is None:
            # Skip empty placeholder nights with 0 sleep
            continue
        start_local = s.get("sleepStartTimestampLocal")
        end_local = s.get("sleepEndTimestampLocal")
        bed_h = _local_epoch_ms_to_clock_hour(start_local, is_bedtime=True)
        wake_h = _local_epoch_ms_to_clock_hour(end_local, is_bedtime=False)
        if wake_h is not None and bed_h is not None:
            wake_cont = wake_h + 24.0 if wake_h < 18.0 else wake_h
            if wake_cont < bed_h:
                wake_cont += 24.0
            mid_h = round((bed_h + wake_cont) / 2.0, 3)
        else:
            wake_cont = None
            mid_h = None

        scores = s.get("sleepScores") or {}
        overall = scores.get("overall") or {}
        sleep_need_obj = s.get("sleepNeed") or {}
        sleep_need_min = _pos_int(sleep_need_obj.get("actual")) or _pos_int(sleep_need_obj.get("baseline"))

        rows.append(
            (
                d,
                sleep_sec,
                _nonneg_int(s.get("deepSleepSeconds")),
                _nonneg_int(s.get("lightSleepSeconds")),
                _nonneg_int(s.get("remSleepSeconds")),
                _nonneg_int(s.get("awakeSleepSeconds")),
                _nonneg_int(s.get("napTimeSeconds")),
                int(start_local) if start_local is not None else None,
                int(end_local) if end_local is not None else None,
                bed_h,
                round(wake_cont, 3) if wake_cont is not None else None,
                mid_h,
                _pos_int(overall.get("value")),
                overall.get("qualifierKey"),
                _opt_float(s.get("avgHeartRate"), positive_only=True),
                _opt_float(s.get("avgSleepStress"), positive_only=True),
                _opt_float(s.get("averageRespirationValue"), positive_only=True),
                _opt_float(s.get("averageSpO2Value"), positive_only=True),
                _pos_int(s.get("lowestSpO2Value")),
                _nonneg_int(s.get("awakeCount")),
                sleep_need_min,
                json.dumps(s),
                now,
            )
        )

    if not rows:
        return 0

    with get_connection(db_path) as conn:
        conn.executemany(
            """
            INSERT INTO sleep_sessions (
                date, sleep_seconds, deep_seconds, light_seconds, rem_seconds, awake_seconds, nap_seconds,
                start_ts_local, end_ts_local, bedtime_hour, wake_hour, midpoint_hour,
                sleep_score, score_qualifier, avg_hr, avg_stress, avg_resp, avg_spo2, lowest_spo2,
                awake_count, sleep_need_min, raw_json, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(date) DO UPDATE SET
                sleep_seconds = excluded.sleep_seconds,
                deep_seconds = excluded.deep_seconds,
                light_seconds = excluded.light_seconds,
                rem_seconds = excluded.rem_seconds,
                awake_seconds = excluded.awake_seconds,
                nap_seconds = excluded.nap_seconds,
                start_ts_local = excluded.start_ts_local,
                end_ts_local = excluded.end_ts_local,
                bedtime_hour = excluded.bedtime_hour,
                wake_hour = excluded.wake_hour,
                midpoint_hour = excluded.midpoint_hour,
                sleep_score = COALESCE(excluded.sleep_score, sleep_sessions.sleep_score),
                score_qualifier = COALESCE(excluded.score_qualifier, sleep_sessions.score_qualifier),
                avg_hr = COALESCE(excluded.avg_hr, sleep_sessions.avg_hr),
                avg_stress = COALESCE(excluded.avg_stress, sleep_sessions.avg_stress),
                avg_resp = COALESCE(excluded.avg_resp, sleep_sessions.avg_resp),
                avg_spo2 = COALESCE(excluded.avg_spo2, sleep_sessions.avg_spo2),
                lowest_spo2 = COALESCE(excluded.lowest_spo2, sleep_sessions.lowest_spo2),
                awake_count = COALESCE(excluded.awake_count, sleep_sessions.awake_count),
                sleep_need_min = COALESCE(excluded.sleep_need_min, sleep_sessions.sleep_need_min),
                raw_json = excluded.raw_json,
                updated_at = excluded.updated_at
            """,
            rows,
        )
    return len(rows)


def upsert_activities(items: list[dict[str, Any]], db_path: Path = DB_PATH) -> int:
    if not items:
        return 0
    now = _now_iso()
    rows = []
    for a in items:
        act_id = a.get("activityId")
        if act_id is None:
            continue
        start_local = a.get("startTimeLocal") or ""
        d = start_local[:10] if len(start_local) >= 10 else ""
        if not d:
            continue
        atype = a.get("activityType") or {}
        sport_key = atype.get("typeKey") or "other"
        rows.append(
            (
                int(act_id),
                d,
                start_local,
                int(a["beginTimestamp"]) if a.get("beginTimestamp") is not None else None,
                a.get("activityName") or sport_key,
                sport_key,
                _opt_float(a.get("distance")),
                _opt_float(a.get("duration")),
                _opt_float(a.get("movingDuration")),
                _opt_float(a.get("elevationGain")),
                _opt_float(a.get("averageSpeed"), positive_only=True),
                _opt_float(a.get("maxSpeed"), positive_only=True),
                _opt_float(a.get("avgGradeAdjustedSpeed"), positive_only=True),
                _opt_float(a.get("averageHR"), positive_only=True),
                _opt_float(a.get("maxHR"), positive_only=True),
                _opt_float(a.get("calories"), positive_only=True),
                _opt_float(a.get("activityTrainingLoad"), positive_only=True),
                _opt_float(a.get("aerobicTrainingEffect")),
                _opt_float(a.get("anaerobicTrainingEffect")),
                a.get("trainingEffectLabel"),
                _opt_float(a.get("avgPower"), positive_only=True),
                _opt_float(a.get("normPower"), positive_only=True),
                _opt_float(a.get("averageRunningCadenceInStepsPerMinute"), positive_only=True),
                _opt_float(a.get("avgStrideLength"), positive_only=True),
                _opt_float(a.get("hrTimeInZone_1")),
                _opt_float(a.get("hrTimeInZone_2")),
                _opt_float(a.get("hrTimeInZone_3")),
                _opt_float(a.get("hrTimeInZone_4")),
                _opt_float(a.get("hrTimeInZone_5")),
                _opt_float(a.get("vO2MaxValue"), positive_only=True),
                int(a["differenceBodyBattery"]) if a.get("differenceBodyBattery") is not None else None,
                json.dumps(a),
                now,
            )
        )

    if not rows:
        return 0

    with get_connection(db_path) as conn:
        conn.executemany(
            """
            INSERT INTO activities (
                activity_id, date, start_time_local, start_ts_ms, name, sport_type,
                distance_m, duration_s, moving_duration_s, elevation_gain_m,
                avg_speed, max_speed, avg_gap_speed, avg_hr, max_hr, calories,
                training_load, aerobic_te, anaerobic_te, te_label,
                avg_power, norm_power, avg_cadence, avg_stride_len,
                hr_z1, hr_z2, hr_z3, hr_z4, hr_z5, vo2max, diff_body_battery,
                raw_json, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(activity_id) DO UPDATE SET
                name = excluded.name,
                sport_type = excluded.sport_type,
                distance_m = excluded.distance_m,
                duration_s = excluded.duration_s,
                moving_duration_s = excluded.moving_duration_s,
                elevation_gain_m = excluded.elevation_gain_m,
                avg_speed = excluded.avg_speed,
                max_speed = excluded.max_speed,
                avg_gap_speed = excluded.avg_gap_speed,
                avg_hr = excluded.avg_hr,
                max_hr = excluded.max_hr,
                calories = excluded.calories,
                training_load = excluded.training_load,
                aerobic_te = excluded.aerobic_te,
                anaerobic_te = excluded.anaerobic_te,
                te_label = excluded.te_label,
                avg_power = excluded.avg_power,
                norm_power = excluded.norm_power,
                avg_cadence = excluded.avg_cadence,
                avg_stride_len = excluded.avg_stride_len,
                hr_z1 = excluded.hr_z1,
                hr_z2 = excluded.hr_z2,
                hr_z3 = excluded.hr_z3,
                hr_z4 = excluded.hr_z4,
                hr_z5 = excluded.hr_z5,
                vo2max = excluded.vo2max,
                diff_body_battery = excluded.diff_body_battery,
                raw_json = excluded.raw_json,
                updated_at = excluded.updated_at
            """,
            rows,
        )
    return len(rows)


def upsert_intraday_day(day_payload: dict[str, Any], db_path: Path = DB_PATH) -> tuple[int, int]:
    day_str = day_payload["date"]
    hr_points = day_payload.get("hrPoints") or []
    hrv_points = day_payload.get("hrvPoints") or []
    hr_meta = day_payload.get("hrMeta") or {}
    hrv_meta = day_payload.get("hrvMeta") or {}

    cutoff_complete = (date.today() - timedelta(days=1)).isoformat()
    is_complete = 1 if day_str < cutoff_complete else 0
    now = _now_iso()

    hr_rows = [
        (int(p[0]), day_str, int(p[1]))
        for p in hr_points
        if len(p) >= 2 and p[0] is not None and p[1] is not None and int(p[1]) > 0
    ]
    hrv_rows = [
        (int(p[0]), day_str, p[1], int(p[2]))
        for p in hrv_points
        if len(p) >= 3 and p[0] is not None and p[2] is not None and int(p[2]) > 0
    ]

    with get_connection(db_path) as conn:
        if hr_rows:
            conn.executemany(
                """
                INSERT INTO intraday_hr (ts_ms, date, bpm) VALUES (?, ?, ?)
                ON CONFLICT(ts_ms) DO UPDATE SET bpm = excluded.bpm, date = excluded.date
                """,
                hr_rows,
            )
        if hrv_rows:
            conn.executemany(
                """
                INSERT INTO intraday_hrv (ts_ms, date, local_time, hrv_ms) VALUES (?, ?, ?, ?)
                ON CONFLICT(ts_ms) DO UPDATE SET
                    hrv_ms = excluded.hrv_ms,
                    local_time = excluded.local_time,
                    date = excluded.date
                """,
                hrv_rows,
            )
        conn.execute(
            """
            INSERT INTO intraday_days_fetched (
                date, hr_count, hrv_count, hr_meta_json, hrv_meta_json, fetched_at, is_complete
            ) VALUES (?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(date) DO UPDATE SET
                hr_count = excluded.hr_count,
                hrv_count = excluded.hrv_count,
                hr_meta_json = excluded.hr_meta_json,
                hrv_meta_json = excluded.hrv_meta_json,
                fetched_at = excluded.fetched_at,
                is_complete = excluded.is_complete
            """,
            (
                day_str,
                len(hr_rows),
                len(hrv_rows),
                json.dumps(hr_meta),
                json.dumps(hrv_meta),
                now,
                is_complete,
            ),
        )
    return len(hr_rows), len(hrv_rows)


# ---------------------------------------------------------------------------
# Queries & State
# ---------------------------------------------------------------------------


def get_missing_intraday_dates(days: list[str], db_path: Path = DB_PATH) -> list[str]:
    if not days:
        return []
    placeholders = ",".join("?" for _ in days)
    with get_connection(db_path) as conn:
        rows = conn.execute(
            f"SELECT date, is_complete FROM intraday_days_fetched WHERE date IN ({placeholders})",
            days,
        ).fetchall()
    complete = {r["date"] for r in rows if r["is_complete"] == 1}
    return [d for d in days if d not in complete]


def query_intraday_range(days: list[str], db_path: Path = DB_PATH) -> dict[str, Any]:
    if not days:
        return {"hrPoints": [], "hrvPoints": [], "dayMeta": {}}
    placeholders = ",".join("?" for _ in days)
    with get_connection(db_path) as conn:
        hr_rows = conn.execute(
            f"SELECT ts_ms, bpm FROM intraday_hr WHERE date IN ({placeholders}) ORDER BY ts_ms ASC",
            days,
        ).fetchall()
        hrv_rows = conn.execute(
            f"SELECT ts_ms, hrv_ms FROM intraday_hrv WHERE date IN ({placeholders}) ORDER BY ts_ms ASC",
            days,
        ).fetchall()
        meta_rows = conn.execute(
            f"SELECT date, hr_meta_json, hrv_meta_json FROM intraday_days_fetched WHERE date IN ({placeholders})",
            days,
        ).fetchall()

    day_meta: dict[str, Any] = {}
    for r in meta_rows:
        day_meta[r["date"]] = {
            "hr": json.loads(r["hr_meta_json"]) if r["hr_meta_json"] else {},
            "hrv": json.loads(r["hrv_meta_json"]) if r["hrv_meta_json"] else {},
        }

    return {
        "hrPoints": [[r["ts_ms"], r["bpm"]] for r in hr_rows],
        "hrvPoints": [[r["ts_ms"], r["hrv_ms"]] for r in hrv_rows],
        "dayMeta": day_meta,
    }


def get_sync_state(db_path: Path = DB_PATH) -> dict[str, str]:
    with get_connection(db_path) as conn:
        rows = conn.execute("SELECT key, value FROM sync_state").fetchall()
    return {r["key"]: r["value"] for r in rows}


def set_sync_state(updates: dict[str, str], db_path: Path = DB_PATH) -> None:
    if not updates:
        return
    with get_connection(db_path) as conn:
        conn.executemany(
            """
            INSERT INTO sync_state (key, value) VALUES (?, ?)
            ON CONFLICT(key) DO UPDATE SET value = excluded.value
            """,
            list(updates.items()),
        )


def get_latest_dates(db_path: Path = DB_PATH) -> dict[str, Any]:
    with get_connection(db_path) as conn:
        row = conn.execute(
            """
            SELECT
                MIN(date) AS min_date,
                MAX(date) AS max_date,
                MAX(CASE WHEN rhr IS NOT NULL THEN date END) AS max_rhr_date,
                MAX(CASE WHEN hrv_avg IS NOT NULL THEN date END) AS max_hrv_date,
                COUNT(*) AS total_rows
            FROM daily_metrics
            """
        ).fetchone()
        sleep_row = conn.execute(
            "SELECT MIN(date) AS min_date, MAX(date) AS max_date, COUNT(*) AS cnt FROM sleep_sessions"
        ).fetchone()
        act_row = conn.execute(
            "SELECT MIN(date) AS min_date, MAX(date) AS max_date, MAX(activity_id) AS max_id, COUNT(*) AS cnt FROM activities"
        ).fetchone()
    return {
        "minDate": row["min_date"],
        "maxDate": row["max_date"],
        "maxRhrDate": row["max_rhr_date"],
        "maxHrvDate": row["max_hrv_date"],
        "totalRows": row["total_rows"],
        "sleepMinDate": sleep_row["min_date"],
        "sleepMaxDate": sleep_row["max_date"],
        "sleepCount": sleep_row["cnt"],
        "activityMinDate": act_row["min_date"],
        "activityMaxDate": act_row["max_date"],
        "activityMaxId": act_row["max_id"],
        "activityCount": act_row["cnt"],
    }


def get_db_stats(db_path: Path = DB_PATH) -> dict[str, Any]:
    with get_connection(db_path) as conn:
        daily = conn.execute(
            """
            SELECT
                COUNT(*) AS total_rows,
                COUNT(rhr) AS rhr_days,
                COUNT(hrv_avg) AS hrv_nights,
                MIN(date) AS first_date,
                MAX(date) AS last_date
            FROM daily_metrics
            """
        ).fetchone()
        hr_pts = conn.execute("SELECT COUNT(*) AS c FROM intraday_hr").fetchone()["c"]
        hrv_pts = conn.execute("SELECT COUNT(*) AS c FROM intraday_hrv").fetchone()["c"]
        intraday_days = conn.execute(
            "SELECT COUNT(*) AS c FROM intraday_days_fetched WHERE hr_count > 0 OR hrv_count > 0"
        ).fetchone()["c"]
        sleep_cnt = conn.execute("SELECT COUNT(*) AS c FROM sleep_sessions").fetchone()["c"]
        act_cnt = conn.execute("SELECT COUNT(*) AS c FROM activities").fetchone()["c"]
    state = get_sync_state(db_path)
    size_bytes = db_path.stat().st_size if db_path.exists() else 0
    return {
        "dbPath": str(db_path),
        "dbSizeBytes": size_bytes,
        "dailyRows": daily["total_rows"],
        "rhrDays": daily["rhr_days"],
        "hrvNights": daily["hrv_nights"],
        "sleepNights": sleep_cnt,
        "activities": act_cnt,
        "firstDate": daily["first_date"],
        "lastDate": daily["last_date"],
        "intradayDays": intraday_days,
        "intradayHrPoints": hr_pts,
        "intradayHrvPoints": hrv_pts,
        "lastSyncAt": state.get("last_sync_at"),
    }


def _rolling_avg(values: list[float | None], window: int) -> list[float | None]:
    out: list[float | None] = []
    for i in range(len(values)):
        lo = max(0, i - window + 1)
        slice_vals = [v for v in values[lo : i + 1] if v is not None]
        if len(slice_vals) >= max(1, min(3, window)):
            out.append(round(sum(slice_vals) / len(slice_vals), 2))
        else:
            out.append(None)
    return out


# ---------------------------------------------------------------------------
# Frontend Payload Builders
# ---------------------------------------------------------------------------


def build_summary_payload(db_path: Path = DB_PATH) -> dict[str, Any]:
    """Build the RHR & HRV Explorer payload from SQLite."""
    with get_connection(db_path) as conn:
        rows = conn.execute(
            """
            SELECT
                date, rhr, min_hr, max_hr,
                hrv_avg, hrv_weekly, hrv_5min_high, hrv_status,
                hrv_base_low_upper, hrv_base_bal_low, hrv_base_bal_high
            FROM daily_metrics
            ORDER BY date ASC
            """
        ).fetchall()

    if not rows:
        return {
            "generatedAt": _now_iso(),
            "dbStats": get_db_stats(db_path),
            "summary": {"totalDays": 0, "rhrCount": 0, "hrvCount": 0},
            "days": [],
        }

    by_date = {r["date"]: r for r in rows}
    first_d = date.fromisoformat(rows[0]["date"])
    last_d = date.fromisoformat(rows[-1]["date"])

    records: list[dict[str, Any]] = []
    rhr_vals: list[float | None] = []
    hrv_vals: list[float | None] = []

    cur = first_d
    while cur <= last_d:
        d_str = cur.isoformat()
        r = by_date.get(d_str)
        rhr = r["rhr"] if r else None
        hrv_avg = r["hrv_avg"] if r else None
        rhr_vals.append(float(rhr) if rhr is not None else None)
        hrv_vals.append(float(hrv_avg) if hrv_avg is not None else None)
        records.append(
            {
                "date": d_str,
                "rhr": rhr,
                "minHr": r["min_hr"] if r else None,
                "maxHr": r["max_hr"] if r else None,
                "hrvAvg": hrv_avg,
                "hrvWeekly": r["hrv_weekly"] if r else None,
                "hrv5MinHigh": r["hrv_5min_high"] if r else None,
                "hrvStatus": r["hrv_status"] if r else None,
                "hrvBaseLowUpper": r["hrv_base_low_upper"] if r else None,
                "hrvBaseBalLow": r["hrv_base_bal_low"] if r else None,
                "hrvBaseBalHigh": r["hrv_base_bal_high"] if r else None,
            }
        )
        cur += timedelta(days=1)

    rhr_7d = _rolling_avg(rhr_vals, 7)
    rhr_30d = _rolling_avg(rhr_vals, 30)
    hrv_7d = _rolling_avg(hrv_vals, 7)
    hrv_30d = _rolling_avg(hrv_vals, 30)

    for i, rec in enumerate(records):
        rec["rhr7d"] = rhr_7d[i]
        rec["rhr30d"] = rhr_30d[i]
        rec["hrv7d"] = hrv_7d[i]
        rec["hrv30d"] = hrv_30d[i]

    first_non_empty = 0
    for i, rec in enumerate(records):
        if rec["rhr"] is not None or rec["hrvAvg"] is not None:
            first_non_empty = i
            break
    records = records[first_non_empty:]

    rhr_valid = [r["rhr"] for r in records if r["rhr"] is not None]
    hrv_valid = [r["hrvAvg"] for r in records if r["hrvAvg"] is not None]
    rhr_dates = [r["date"] for r in records if r["rhr"] is not None]
    hrv_dates = [r["date"] for r in records if r["hrvAvg"] is not None]

    return {
        "generatedAt": _now_iso(),
        "dbStats": get_db_stats(db_path),
        "summary": {
            "totalDays": len(records),
            "rhrCount": len(rhr_valid),
            "rhrFirstDate": rhr_dates[0] if rhr_dates else None,
            "rhrLastDate": rhr_dates[-1] if rhr_dates else None,
            "rhrMin": min(rhr_valid) if rhr_valid else None,
            "rhrMax": max(rhr_valid) if rhr_valid else None,
            "rhrMean": round(sum(rhr_valid) / len(rhr_valid), 1) if rhr_valid else None,
            "hrvCount": len(hrv_valid),
            "hrvFirstDate": hrv_dates[0] if hrv_dates else None,
            "hrvLastDate": hrv_dates[-1] if hrv_dates else None,
            "hrvMin": min(hrv_valid) if hrv_valid else None,
            "hrvMax": max(hrv_valid) if hrv_valid else None,
            "hrvMean": round(sum(hrv_valid) / len(hrv_valid), 1) if hrv_valid else None,
        },
        "days": records,
    }


def build_sleep_payload(db_path: Path = DB_PATH) -> dict[str, Any]:
    """Build the Sleep Studio payload joined with daily HRV & RHR from SQLite."""
    with get_connection(db_path) as conn:
        rows = conn.execute(
            """
            SELECT
                s.date, s.sleep_seconds, s.deep_seconds, s.light_seconds, s.rem_seconds,
                s.awake_seconds, s.nap_seconds, s.bedtime_hour, s.wake_hour, s.midpoint_hour,
                s.sleep_score, s.score_qualifier, s.avg_hr, s.avg_stress, s.avg_resp,
                s.avg_spo2, s.lowest_spo2, s.awake_count, s.sleep_need_min,
                d.rhr, d.hrv_avg, d.hrv_status
            FROM sleep_sessions s
            LEFT JOIN daily_metrics d ON d.date = s.date
            ORDER BY s.date ASC
            """
        ).fetchall()

    nights: list[dict[str, Any]] = []
    dur_hrs: list[float | None] = []
    scores: list[float | None] = []
    beds: list[float | None] = []
    wakes: list[float | None] = []
    mids: list[float | None] = []
    stresses: list[float | None] = []
    deep_pcts: list[float | None] = []
    rem_pcts: list[float | None] = []

    for r in rows:
        sec = r["sleep_seconds"] or 0
        hrs = round(sec / 3600.0, 2) if sec > 0 else None
        deep_h = round((r["deep_seconds"] or 0) / 3600.0, 2)
        rem_h = round((r["rem_seconds"] or 0) / 3600.0, 2)
        light_h = round((r["light_seconds"] or 0) / 3600.0, 2)
        awake_h = round((r["awake_seconds"] or 0) / 3600.0, 2)
        deep_pct = round(100.0 * (r["deep_seconds"] or 0) / sec, 1) if sec > 0 and r["deep_seconds"] is not None else None
        rem_pct = round(100.0 * (r["rem_seconds"] or 0) / sec, 1) if sec > 0 and r["rem_seconds"] is not None else None
        total_in_bed = sec + (r["awake_seconds"] or 0)
        eff = round(100.0 * sec / total_in_bed, 1) if total_in_bed > 0 else None

        # Filter obvious clock outliers (e.g., daytime naps mislogged as main sleep)
        bed = r["bedtime_hour"]
        wake = r["wake_hour"]
        mid = r["midpoint_hour"]
        if bed is not None and (bed < 18.0 or bed > 30.0):
            bed = None
            wake = None
            mid = None
        if wake is not None and (wake < 23.0 or wake > 39.0):
            wake = None
            mid = None

        dt = date.fromisoformat(r["date"])
        dow = dt.weekday()  # 0=Mon..6=Sun

        dur_hrs.append(hrs)
        scores.append(float(r["sleep_score"]) if r["sleep_score"] is not None else None)
        beds.append(bed)
        wakes.append(wake)
        mids.append(mid)
        stresses.append(r["avg_stress"])
        deep_pcts.append(deep_pct)
        rem_pcts.append(rem_pct)

        nights.append(
            {
                "date": r["date"],
                "dow": dow,
                "hours": hrs,
                "deepH": deep_h,
                "remH": rem_h,
                "lightH": light_h,
                "awakeH": awake_h,
                "deepPct": deep_pct,
                "remPct": rem_pct,
                "efficiency": eff,
                "bedHour": bed,
                "wakeHour": wake,
                "midHour": mid,
                "score": r["sleep_score"],
                "qualifier": r["score_qualifier"],
                "avgHr": r["avg_hr"],
                "stress": r["avg_stress"],
                "resp": r["avg_resp"],
                "spo2": r["avg_spo2"],
                "awakeCount": r["awake_count"],
                "sleepNeedH": round(r["sleep_need_min"] / 60.0, 2) if r["sleep_need_min"] else None,
                "rhr": r["rhr"],
                "hrvAvg": r["hrv_avg"],
                "hrvStatus": r["hrv_status"],
            }
        )

    dur_30 = _rolling_avg(dur_hrs, 30)
    score_30 = _rolling_avg(scores, 30)
    bed_30 = _rolling_avg(beds, 30)
    wake_30 = _rolling_avg(wakes, 30)
    mid_30 = _rolling_avg(mids, 30)
    stress_30 = _rolling_avg(stresses, 30)
    deep_30 = _rolling_avg(deep_pcts, 30)
    rem_30 = _rolling_avg(rem_pcts, 30)

    for i, n in enumerate(nights):
        n["hours30d"] = dur_30[i]
        n["score30d"] = score_30[i]
        n["bed30d"] = bed_30[i]
        n["wake30d"] = wake_30[i]
        n["mid30d"] = mid_30[i]
        n["stress30d"] = stress_30[i]
        n["deepPct30d"] = deep_30[i]
        n["remPct30d"] = rem_30[i]

    # Social jetlag: mean midpoint on Sat/Sun mornings (dow in 5, 6) minus Tue-Fri mornings (dow in 1, 2, 3, 4)
    wk_mids = [n["midHour"] for n in nights if n["midHour"] is not None and n["dow"] in (0, 1, 2, 3, 4)]
    we_mids = [n["midHour"] for n in nights if n["midHour"] is not None and n["dow"] in (5, 6)]
    social_jetlag_min = (
        round((sum(we_mids) / len(we_mids) - sum(wk_mids) / len(wk_mids)) * 60.0, 0)
        if wk_mids and we_mids
        else None
    )

    valid_hrs = [n["hours"] for n in nights if n["hours"] is not None]
    valid_scores = [n["score"] for n in nights if n["score"] is not None]
    valid_stress = [n["stress"] for n in nights if n["stress"] is not None]

    return {
        "generatedAt": _now_iso(),
        "dbStats": get_db_stats(db_path),
        "summary": {
            "totalNights": len(nights),
            "firstDate": nights[0]["date"] if nights else None,
            "lastDate": nights[-1]["date"] if nights else None,
            "avgHours": round(sum(valid_hrs) / len(valid_hrs), 2) if valid_hrs else None,
            "avgScore": round(sum(valid_scores) / len(valid_scores), 1) if valid_scores else None,
            "avgStress": round(sum(valid_stress) / len(valid_stress), 1) if valid_stress else None,
            "socialJetlagMin": social_jetlag_min,
        },
        "nights": nights,
    }


def build_activities_payload(db_path: Path = DB_PATH) -> dict[str, Any]:
    """Build the Activities Lab payload including CTL/ATL/TSB training load curve joined with HRV."""
    with get_connection(db_path) as conn:
        act_rows = conn.execute(
            """
            SELECT
                activity_id, date, start_time_local, start_ts_ms, name, sport_type,
                distance_m, duration_s, moving_duration_s, elevation_gain_m,
                avg_speed, max_speed, avg_gap_speed, avg_hr, max_hr, calories,
                training_load, aerobic_te, anaerobic_te, te_label,
                avg_power, norm_power, avg_cadence, avg_stride_len,
                hr_z1, hr_z2, hr_z3, hr_z4, hr_z5, vo2max, diff_body_battery
            FROM activities
            ORDER BY date ASC, start_ts_ms ASC
            """
        ).fetchall()
        daily_rows = conn.execute(
            "SELECT date, rhr, hrv_avg FROM daily_metrics ORDER BY date ASC"
        ).fetchall()

    activities: list[dict[str, Any]] = []
    daily_load: dict[str, float] = {}
    sport_counts: dict[str, int] = {}

    for r in act_rows:
        sport = r["sport_type"] or "other"
        sport_counts[sport] = sport_counts.get(sport, 0) + 1

        dist_m = r["distance_m"] or 0.0
        dur_s = r["duration_s"] or 0.0
        avg_spd = r["avg_gap_speed"] or r["avg_speed"]
        avg_hr = r["avg_hr"]
        # Aerobic efficiency = meters traveled per heartbeat = (speed_m_per_s * 60) / avg_hr
        efficiency = None
        if avg_spd and avg_hr and avg_hr >= 95 and dur_s >= 600 and dist_m >= 1000:
            efficiency = round((avg_spd * 60.0) / avg_hr, 3)

        # Training load (fallback proxy if older activity lacks Garmin EPOC load)
        load = r["training_load"]
        if load is None and dur_s > 0:
            intensity = ((avg_hr / 150.0) ** 2) if avg_hr else 0.7
            load = round((dur_s / 60.0) * intensity * 1.4, 1)

        if load is not None:
            daily_load[r["date"]] = daily_load.get(r["date"], 0.0) + float(load)

        activities.append(
            {
                "id": r["activity_id"],
                "date": r["date"],
                "startLocal": r["start_time_local"],
                "name": r["name"],
                "sport": sport,
                "distKm": round(dist_m / 1000.0, 2),
                "distMi": round(dist_m / 1609.344, 2),
                "durMin": round(dur_s / 60.0, 1),
                "elevM": round(r["elevation_gain_m"] or 0.0, 0),
                "avgSpeed": round(r["avg_speed"], 3) if r["avg_speed"] else None,
                "avgGapSpeed": round(r["avg_gap_speed"], 3) if r["avg_gap_speed"] else None,
                "avgHr": round(avg_hr, 1) if avg_hr else None,
                "maxHr": round(r["max_hr"], 0) if r["max_hr"] else None,
                "calories": round(r["calories"], 0) if r["calories"] else None,
                "load": round(load, 1) if load is not None else None,
                "aerobicTe": round(r["aerobic_te"], 1) if r["aerobic_te"] is not None else None,
                "anaerobicTe": round(r["anaerobic_te"], 1) if r["anaerobic_te"] is not None else None,
                "teLabel": r["te_label"],
                "avgPower": round(r["avg_power"], 0) if r["avg_power"] else None,
                "cadence": round(r["avg_cadence"], 0) if r["avg_cadence"] else None,
                "efficiency": efficiency,
                "z1": round((r["hr_z1"] or 0.0) / 60.0, 1),
                "z2": round((r["hr_z2"] or 0.0) / 60.0, 1),
                "z3": round((r["hr_z3"] or 0.0) / 60.0, 1),
                "z4": round((r["hr_z4"] or 0.0) / 60.0, 1),
                "z5": round((r["hr_z5"] or 0.0) / 60.0, 1),
                "vo2max": r["vo2max"],
            }
        )

    # Build continuous daily CTL (42d EWMA), ATL (7d EWMA), TSB (Fitness - Fatigue) + HRV30d
    hrv_by_date = {r["date"]: r["hrv_avg"] for r in daily_rows}
    rhr_by_date = {r["date"]: r["rhr"] for r in daily_rows}

    all_dates = sorted(set(daily_load.keys()) | set(hrv_by_date.keys()))
    load_series: list[dict[str, Any]] = []
    if all_dates:
        start_d = date.fromisoformat(all_dates[0])
        end_d = date.fromisoformat(all_dates[-1])
        ctl = 0.0
        atl = 0.0
        alpha_ctl = 1.0 - math.exp(-1.0 / 42.0)
        alpha_atl = 1.0 - math.exp(-1.0 / 7.0)
        hrv_seq: list[float | None] = []
        cur = start_d
        while cur <= end_d:
            d_str = cur.isoformat()
            day_l = daily_load.get(d_str, 0.0)
            ctl = ctl + alpha_ctl * (day_l - ctl)
            atl = atl + alpha_atl * (day_l - atl)
            tsb = ctl - atl
            h = hrv_by_date.get(d_str)
            hrv_seq.append(float(h) if h is not None else None)
            load_series.append(
                {
                    "date": d_str,
                    "load": round(day_l, 1),
                    "ctl": round(ctl, 1),
                    "atl": round(atl, 1),
                    "tsb": round(tsb, 1),
                    "hrv": h,
                    "rhr": rhr_by_date.get(d_str),
                }
            )
            cur += timedelta(days=1)

        hrv_30 = _rolling_avg(hrv_seq, 30)
        for i, item in enumerate(load_series):
            item["hrv30d"] = hrv_30[i]

    total_km = round(sum(a["distKm"] for a in activities), 1)
    total_mi = round(sum(a["distMi"] for a in activities), 1)
    total_hrs = round(sum(a["durMin"] for a in activities) / 60.0, 1)
    top_sports = sorted(sport_counts.items(), key=lambda kv: kv[1], reverse=True)

    return {
        "generatedAt": _now_iso(),
        "dbStats": get_db_stats(db_path),
        "summary": {
            "totalActivities": len(activities),
            "firstDate": activities[0]["date"] if activities else None,
            "lastDate": activities[-1]["date"] if activities else None,
            "totalKm": total_km,
            "totalMi": total_mi,
            "totalHours": total_hrs,
            "topSports": [{"sport": k, "count": v} for k, v in top_sports],
        },
        "activities": activities,
        "loadSeries": load_series,
    }


def migrate_existing_json_to_sqlite(db_path: Path = DB_PATH) -> dict[str, int]:
    """One-time lossless import of already-fetched JSON files in ./data/ into SQLite."""
    init_db(db_path)
    counts = {"daily": 0, "hrv": 0, "intradayDays": 0, "hrPts": 0, "hrvPts": 0}

    daily_raw_path = DATA_DIR / "daily_summaries_raw.json"
    if daily_raw_path.exists():
        raw = json.loads(daily_raw_path.read_text(encoding="utf-8"))
        items = list(raw.values()) if isinstance(raw, dict) else raw
        counts["daily"] = upsert_daily_summaries(items, db_path)

    hrv_raw_path = DATA_DIR / "hrv_summaries_raw.json"
    if hrv_raw_path.exists():
        raw = json.loads(hrv_raw_path.read_text(encoding="utf-8"))
        items = list(raw.values()) if isinstance(raw, dict) else raw
        counts["hrv"] = upsert_hrv_summaries(items, db_path)

    intraday_dir = DATA_DIR / "intraday"
    if intraday_dir.exists():
        for p in sorted(intraday_dir.glob("*.json")):
            try:
                payload = json.loads(p.read_text(encoding="utf-8"))
                if isinstance(payload, dict) and payload.get("date"):
                    hr_n, hrv_n = upsert_intraday_day(payload, db_path)
                    counts["intradayDays"] += 1
                    counts["hrPts"] += hr_n
                    counts["hrvPts"] += hrv_n
            except Exception:
                pass

    latest = get_latest_dates(db_path)
    if latest["maxDate"]:
        set_sync_state(
            {
                "last_sync_at": _now_iso(),
                "last_daily_synced_date": latest["maxRhrDate"] or latest["maxDate"],
                "last_hrv_synced_date": latest["maxHrvDate"] or latest["maxDate"],
            },
            db_path,
        )

    return counts


if __name__ == "__main__":
    init_db()
    print("DB stats:", json.dumps(get_db_stats(), indent=2))
