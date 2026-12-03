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

            CREATE TABLE IF NOT EXISTS vo2max_readings (
                date TEXT NOT NULL,
                category TEXT NOT NULL,
                vo2_precise REAL,
                vo2_value REAL,
                sport TEXT,
                sub_sport TEXT,
                raw_json TEXT,
                updated_at TEXT NOT NULL,
                PRIMARY KEY (date, category)
            );
            CREATE INDEX IF NOT EXISTS idx_vo2max_date ON vo2max_readings(date);

            CREATE TABLE IF NOT EXISTS fitness_age_snapshots (
                date TEXT PRIMARY KEY,
                chronological_age REAL,
                fitness_age REAL,
                achievable_age REAL,
                components_json TEXT,
                raw_json TEXT,
                updated_at TEXT NOT NULL
            );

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


def upsert_vo2max_readings(items: list[dict[str, Any]], db_path: Path = DB_PATH) -> int:
    if not items:
        return 0
    now = _now_iso()
    rows = []
    for entry in items:
        if not isinstance(entry, dict):
            continue
        for cat in ("generic", "cycling", "rowing"):
            sub = entry.get(cat)
            if not isinstance(sub, dict):
                continue
            d = sub.get("calendarDate")
            v_prec = _opt_float(sub.get("vo2MaxPreciseValue"), positive_only=True)
            v_int = _opt_float(sub.get("vo2MaxValue"), positive_only=True)
            if not d or (v_prec is None and v_int is None):
                continue
            rows.append(
                (
                    d,
                    cat,
                    v_prec if v_prec is not None else v_int,
                    v_int if v_int is not None else (round(v_prec) if v_prec is not None else None),
                    sub.get("sport"),
                    sub.get("subSport"),
                    json.dumps(sub),
                    now,
                )
            )
    if not rows:
        return 0
    with get_connection(db_path) as conn:
        conn.executemany(
            """
            INSERT INTO vo2max_readings (
                date, category, vo2_precise, vo2_value, sport, sub_sport, raw_json, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(date, category) DO UPDATE SET
                vo2_precise = COALESCE(excluded.vo2_precise, vo2max_readings.vo2_precise),
                vo2_value = COALESCE(excluded.vo2_value, vo2max_readings.vo2_value),
                sport = COALESCE(excluded.sport, vo2max_readings.sport),
                sub_sport = COALESCE(excluded.sub_sport, vo2max_readings.sub_sport),
                raw_json = excluded.raw_json,
                updated_at = excluded.updated_at
            """,
            rows,
        )
    return len(rows)


def upsert_fitness_age(payload: Any, fallback_date: str, db_path: Path = DB_PATH) -> int:
    if not payload:
        return 0
    obj = None
    if isinstance(payload, list):
        for item in payload:
            if isinstance(item, dict) and item.get("fitnessAge") is not None:
                obj = item
                break
    elif isinstance(payload, dict) and payload.get("fitnessAge") is not None:
        obj = payload
    if not obj:
        return 0
    last_upd = str(obj.get("lastUpdated") or "")
    d = last_upd[:10] if len(last_upd) >= 10 else fallback_date
    now = _now_iso()
    with get_connection(db_path) as conn:
        conn.execute(
            """
            INSERT INTO fitness_age_snapshots (
                date, chronological_age, fitness_age, achievable_age, components_json, raw_json, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(date) DO UPDATE SET
                chronological_age = excluded.chronological_age,
                fitness_age = excluded.fitness_age,
                achievable_age = excluded.achievable_age,
                components_json = excluded.components_json,
                raw_json = excluded.raw_json,
                updated_at = excluded.updated_at
            """,
            (
                d,
                _opt_float(obj.get("chronologicalAge"), positive_only=True),
                _opt_float(obj.get("fitnessAge"), positive_only=True),
                _opt_float(obj.get("achievableFitnessAge"), positive_only=True),
                json.dumps(obj.get("components") or {}),
                json.dumps(obj),
                now,
            ),
        )
    return 1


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
        vo2_row = conn.execute(
            "SELECT MIN(date) AS min_date, MAX(date) AS max_date, COUNT(*) AS cnt FROM vo2max_readings"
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
        "vo2MinDate": vo2_row["min_date"],
        "vo2MaxDate": vo2_row["max_date"],
        "vo2Count": vo2_row["cnt"],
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
        vo2_cnt = conn.execute("SELECT COUNT(*) AS c FROM vo2max_readings").fetchone()["c"]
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
        "vo2Readings": vo2_cnt,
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


def build_vo2max_payload(db_path: Path = DB_PATH) -> dict[str, Any]:
    """Build the VO2 Max Studio payload joined with CTL, RHR, HRV, Running Efficiency, and Fitness Age."""
    with get_connection(db_path) as conn:
        vo2_rows = conn.execute(
            """
            SELECT date, category, vo2_precise, vo2_value, sport, sub_sport
            FROM vo2max_readings
            ORDER BY date ASC, category ASC
            """
        ).fetchall()
        fa_row = conn.execute(
            """
            SELECT date, chronological_age, fitness_age, achievable_age, components_json
            FROM fitness_age_snapshots
            ORDER BY date DESC
            LIMIT 1
            """
        ).fetchone()
        daily_rows = conn.execute(
            "SELECT date, rhr, hrv_avg FROM daily_metrics ORDER BY date ASC"
        ).fetchall()
        act_rows = conn.execute(
            """
            SELECT date, sport_type, distance_m, duration_s, avg_speed, avg_gap_speed, avg_hr,
                   training_load, hr_z1, hr_z2, hr_z3, hr_z4, hr_z5
            FROM activities
            ORDER BY date ASC
            """
        ).fetchall()

    # Build daily CTL, RHR 30d, HRV 30d, plus monthly training stats (miles, hours, Z4-5 share)
    daily_load: dict[str, float] = {}
    run_eff_by_date: dict[str, list[float]] = {}
    monthly_train: dict[str, dict[str, float]] = {}

    run_sports = {"running", "treadmill_running", "track_running", "trail_running"}
    for a in act_rows:
        d = a["date"]
        ym = d[:7]
        dur_s = a["duration_s"] or 0.0
        dist_m = a["distance_m"] or 0.0
        avg_hr = a["avg_hr"]
        load = a["training_load"]
        if load is None and dur_s > 0:
            intensity = ((avg_hr / 150.0) ** 2) if avg_hr else 0.7
            load = round((dur_s / 60.0) * intensity * 1.4, 1)
        if load is not None:
            daily_load[d] = daily_load.get(d, 0.0) + float(load)

        if a["sport_type"] in run_sports:
            spd = a["avg_gap_speed"] or a["avg_speed"]
            if spd and avg_hr and avg_hr >= 95 and dur_s >= 600 and dist_m >= 1000:
                run_eff_by_date.setdefault(d, []).append((spd * 60.0) / avg_hr)

        mt = monthly_train.setdefault(
            ym, {"miles": 0.0, "hours": 0.0, "load": 0.0, "z_tot": 0.0, "z_hard": 0.0}
        )
        mt["miles"] += dist_m / 1609.344
        mt["hours"] += dur_s / 3600.0
        mt["load"] += float(load or 0.0)
        z1 = a["hr_z1"] or 0.0
        z2 = a["hr_z2"] or 0.0
        z3 = a["hr_z3"] or 0.0
        z4 = a["hr_z4"] or 0.0
        z5 = a["hr_z5"] or 0.0
        mt["z_tot"] += z1 + z2 + z3 + z4 + z5
        mt["z_hard"] += z4 + z5

    rhr_by_date = {r["date"]: r["rhr"] for r in daily_rows}
    hrv_by_date = {r["date"]: r["hrv_avg"] for r in daily_rows}

    all_dates = sorted(set(daily_load.keys()) | set(rhr_by_date.keys()) | {r["date"] for r in vo2_rows})
    context_by_date: dict[str, dict[str, Any]] = {}
    daily_context: list[dict[str, Any]] = []
    if all_dates:
        start_d = date.fromisoformat(all_dates[0])
        end_d = date.fromisoformat(all_dates[-1])
        ctl = 0.0
        alpha_ctl = 1.0 - math.exp(-1.0 / 42.0)
        rhr_seq: list[float | None] = []
        hrv_seq: list[float | None] = []
        date_seq: list[str] = []
        ctl_seq: list[float] = []
        cur = start_d
        while cur <= end_d:
            d_str = cur.isoformat()
            day_l = daily_load.get(d_str, 0.0)
            ctl = ctl + alpha_ctl * (day_l - ctl)
            rhr_v = rhr_by_date.get(d_str)
            hrv_v = hrv_by_date.get(d_str)
            date_seq.append(d_str)
            ctl_seq.append(round(ctl, 1))
            rhr_seq.append(float(rhr_v) if rhr_v is not None else None)
            hrv_seq.append(float(hrv_v) if hrv_v is not None else None)
            cur += timedelta(days=1)

        rhr_30 = _rolling_avg(rhr_seq, 30)
        hrv_30 = _rolling_avg(hrv_seq, 30)
        for i, d_str in enumerate(date_seq):
            effs = run_eff_by_date.get(d_str)
            eff_val = round(sum(effs) / len(effs), 3) if effs else None
            ctx = {
                "date": d_str,
                "ctl": ctl_seq[i],
                "rhr": rhr_by_date.get(d_str),
                "rhr30d": rhr_30[i],
                "hrv": hrv_by_date.get(d_str),
                "hrv30d": hrv_30[i],
                "runEff": eff_val,
            }
            context_by_date[d_str] = ctx
            daily_context.append(ctx)

    readings: list[dict[str, Any]] = []
    categories_present: set[str] = set()
    for r in vo2_rows:
        cat = r["category"]
        categories_present.add(cat)
        ctx = context_by_date.get(r["date"]) or {}
        readings.append(
            {
                "date": r["date"],
                "category": cat,
                "vo2": round(float(r["vo2_precise"]), 2) if r["vo2_precise"] is not None else None,
                "vo2Int": round(float(r["vo2_value"]), 1) if r["vo2_value"] is not None else None,
                "sport": r["sport"],
                "subSport": r["sub_sport"],
                "ctl": ctx.get("ctl"),
                "rhr": ctx.get("rhr"),
                "rhr30d": ctx.get("rhr30d"),
                "hrv30d": ctx.get("hrv30d"),
                "runEff": ctx.get("runEff"),
            }
        )

    # Monthly VO2 velocity vs monthly training dose (for generic/running VO2 max)
    gen_by_month: dict[str, list[float]] = {}
    for rec in readings:
        if rec["category"] == "generic" and rec["vo2"] is not None:
            gen_by_month.setdefault(rec["date"][:7], []).append(rec["vo2"])

    sorted_months = sorted(gen_by_month.keys())
    monthly_velocity: list[dict[str, Any]] = []
    for i in range(1, len(sorted_months)):
        ym = sorted_months[i]
        prev_ym = sorted_months[i - 1]
        cur_avg = sum(gen_by_month[ym]) / len(gen_by_month[ym])
        prev_avg = sum(gen_by_month[prev_ym]) / len(gen_by_month[prev_ym])
        delta = round(cur_avg - prev_avg, 2)
        mt = monthly_train.get(ym) or {"miles": 0.0, "hours": 0.0, "load": 0.0, "z_tot": 0.0, "z_hard": 0.0}
        hard_pct = round(100.0 * mt["z_hard"] / mt["z_tot"], 1) if mt["z_tot"] > 0 else None
        monthly_velocity.append(
            {
                "month": ym,
                "vo2Avg": round(cur_avg, 2),
                "delta": delta,
                "miles": round(mt["miles"], 1),
                "hours": round(mt["hours"], 1),
                "load": round(mt["load"], 0),
                "hardPct": hard_pct,
                "samples": len(gen_by_month[ym]),
            }
        )

    gen_vals = [r["vo2"] for r in readings if r["category"] == "generic" and r["vo2"] is not None]
    gen_recs = [r for r in readings if r["category"] == "generic" and r["vo2"] is not None]
    peak_rec = max(gen_recs, key=lambda r: r["vo2"]) if gen_recs else None

    fitness_age = None
    if fa_row:
        fitness_age = {
            "date": fa_row["date"],
            "chronologicalAge": fa_row["chronological_age"],
            "fitnessAge": round(fa_row["fitness_age"], 1) if fa_row["fitness_age"] is not None else None,
            "achievableAge": round(fa_row["achievable_age"], 1) if fa_row["achievable_age"] is not None else None,
            "components": json.loads(fa_row["components_json"]) if fa_row["components_json"] else {},
        }

    return {
        "generatedAt": _now_iso(),
        "dbStats": get_db_stats(db_path),
        "summary": {
            "totalReadings": len(readings),
            "categories": sorted(categories_present),
            "firstDate": readings[0]["date"] if readings else None,
            "lastDate": readings[-1]["date"] if readings else None,
            "latestVo2": gen_recs[-1]["vo2"] if gen_recs else None,
            "latestDate": gen_recs[-1]["date"] if gen_recs else None,
            "meanVo2": round(sum(gen_vals) / len(gen_vals), 2) if gen_vals else None,
            "minVo2": min(gen_vals) if gen_vals else None,
            "maxVo2": peak_rec["vo2"] if peak_rec else None,
            "peakDate": peak_rec["date"] if peak_rec else None,
        },
        "fitnessAge": fitness_age,
        "readings": readings,
        "dailyContext": daily_context,
        "monthlyVelocity": monthly_velocity,
    }


def _fmt_clock_hour(h: float | None) -> str | None:
    if h is None:
        return None
    h_mod = h % 24.0
    hh = int(h_mod)
    mm = int(round((h_mod - hh) * 60))
    if mm == 60:
        hh = (hh + 1) % 24
        mm = 0
    ampm = "AM" if hh < 12 else "PM"
    h12 = hh % 12 or 12
    return f"{h12}:{mm:02d} {ampm}"


def _fmt_pace_sec(sec: float) -> str:
    s = int(round(sec))
    return f"{s // 60}:{s % 60:02d}"


def _fmt_hms(sec: float) -> str:
    s = int(round(sec))
    h = s // 3600
    m = (s % 3600) // 60
    r = s % 60
    if h > 0:
        return f"{h}:{m:02d}:{r:02d}"
    return f"{m}:{r:02d}"


def _pretty_sport(sport_type: str | None) -> str:
    if not sport_type:
        return "Workout"
    return sport_type.replace("_", " ").title()


def build_wrapped_payload(db_path: Path = DB_PATH) -> dict[str, Any]:
    """Build Spotify-Wrapped-style annual (and All-Time) highlights from local SQLite."""
    with get_connection(db_path) as conn:
        daily_rows = conn.execute(
            """
            SELECT date, rhr, min_hr, max_hr, steps, stress_avg, hrv_avg, daily_raw_json
            FROM daily_metrics
            ORDER BY date ASC
            """
        ).fetchall()
        sleep_rows = conn.execute(
            """
            SELECT date, sleep_seconds, deep_seconds, rem_seconds, bedtime_hour, wake_hour,
                   sleep_score, avg_stress, avg_hr
            FROM sleep_sessions
            ORDER BY date ASC
            """
        ).fetchall()
        act_rows = conn.execute(
            """
            SELECT activity_id, date, start_time_local, name, sport_type, distance_m,
                   duration_s, elevation_gain_m, avg_speed, max_speed, avg_hr, max_hr,
                   calories, training_load, aerobic_te, raw_json
            FROM activities
            ORDER BY date ASC, start_ts_ms ASC
            """
        ).fetchall()
        vo2_rows = conn.execute(
            """
            SELECT date, vo2_precise
            FROM vo2max_readings
            WHERE category = 'generic' AND vo2_precise IS NOT NULL
            ORDER BY date ASC
            """
        ).fetchall()

    # Parse daily rows once
    dailies: list[dict[str, Any]] = []
    for r in daily_rows:
        floors = None
        floors_m = 0.0
        step_dist_m = 0.0
        active_cals = None
        total_cals = None
        bb_max = None
        bb_charged = None
        bb_min = None
        vig_min = 0
        mod_min = 0
        if r["daily_raw_json"]:
            try:
                raw = json.loads(r["daily_raw_json"])
                mv = raw.get("movement") or {}
                st_obj = mv.get("steps") or {}
                if st_obj.get("distanceInMeters") is not None:
                    step_dist_m = float(st_obj["distanceInMeters"])
                fl_obj = mv.get("floorsAscended") or {}
                if fl_obj.get("value") is not None:
                    floors = int(round(float(fl_obj["value"])))
                if fl_obj.get("distanceInMeters") is not None:
                    floors_m = float(fl_obj["distanceInMeters"])
                cal_obj = raw.get("calories") or {}
                if cal_obj.get("burnedActive") is not None:
                    active_cals = float(cal_obj["burnedActive"])
                if cal_obj.get("burnedTotal") is not None:
                    total_cals = float(cal_obj["burnedTotal"])
                bb = raw.get("bodyBattery") or {}
                if bb.get("maxValue") is not None:
                    bb_max = int(bb["maxValue"])
                if bb.get("chargedValue") is not None:
                    bb_charged = int(bb["chargedValue"])
                if bb.get("minValue") is not None:
                    bb_min = int(bb["minValue"])
                im = raw.get("intensityMinutes") or {}
                vig_min = int(im.get("vigorous") or 0)
                mod_min = int(im.get("moderate") or 0)
            except Exception:
                pass
        dailies.append(
            {
                "date": r["date"],
                "year": r["date"][:4],
                "month": int(r["date"][5:7]) - 1,
                "rhr": r["rhr"],
                "steps": r["steps"],
                "stepDistM": step_dist_m,
                "floors": floors,
                "floorsM": floors_m,
                "stress": r["stress_avg"],
                "hrv": r["hrv_avg"],
                "activeCals": active_cals,
                "totalCals": total_cals,
                "bbMax": bb_max,
                "bbCharged": bb_charged,
                "bbMin": bb_min,
                "intensityMin": mod_min + 2 * vig_min,
            }
        )

    sleeps: list[dict[str, Any]] = []
    for r in sleep_rows:
        sec = r["sleep_seconds"] or 0
        hrs = round(sec / 3600.0, 2) if sec > 0 else None
        deep_pct = round(100.0 * (r["deep_seconds"] or 0) / sec, 1) if sec > 0 and r["deep_seconds"] is not None else None
        rem_pct = round(100.0 * (r["rem_seconds"] or 0) / sec, 1) if sec > 0 and r["rem_seconds"] is not None else None
        sleeps.append(
            {
                "date": r["date"],
                "year": r["date"][:4],
                "month": int(r["date"][5:7]) - 1,
                "hours": hrs,
                "deepPct": deep_pct,
                "remPct": rem_pct,
                "deepH": round((r["deep_seconds"] or 0) / 3600.0, 2) if r["deep_seconds"] else 0.0,
                "bedHour": r["bedtime_hour"],
                "wakeHour": r["wake_hour"],
                "score": r["sleep_score"],
                "stress": r["avg_stress"],
                "avgHr": r["avg_hr"],
            }
        )

    acts: list[dict[str, Any]] = []
    for r in act_rows:
        loc = None
        fast_mile = None
        fast_5k = None
        fast_1k = None
        is_pr = False
        if r["raw_json"]:
            try:
                raw = json.loads(r["raw_json"])
                loc = (raw.get("locationName") or "").strip() or None
                fm = raw.get("fastestSplit_1609")
                if fm is not None and 240 <= float(fm) <= 1200:
                    fast_mile = float(fm)
                f5 = raw.get("fastestSplit_5000")
                if f5 is not None and 800 <= float(f5) <= 3600:
                    fast_5k = float(f5)
                f1 = raw.get("fastestSplit_1000")
                if f1 is not None and 140 <= float(f1) <= 800:
                    fast_1k = float(f1)
                is_pr = bool(raw.get("pr") or raw.get("isPR"))
            except Exception:
                pass
        start_hour = None
        start_time_str = None
        stl = r["start_time_local"] or ""
        if len(stl) >= 16:
            try:
                hh = int(stl[11:13])
                mm = int(stl[14:16])
                start_hour = hh + mm / 60.0
                start_time_str = _fmt_clock_hour(start_hour)
            except Exception:
                pass
        acts.append(
            {
                "id": r["activity_id"],
                "date": r["date"],
                "year": r["date"][:4],
                "month": int(r["date"][5:7]) - 1,
                "name": (r["name"] or _pretty_sport(r["sport_type"])).strip(),
                "sport": r["sport_type"] or "other",
                "sportLabel": _pretty_sport(r["sport_type"]),
                "distMiles": round((r["distance_m"] or 0.0) / 1609.344, 2),
                "durHours": round((r["duration_s"] or 0.0) / 3600.0, 2),
                "durSec": float(r["duration_s"] or 0.0),
                "elevFt": round((r["elevation_gain_m"] or 0.0) * 3.28084, 0),
                "avgHr": r["avg_hr"],
                "maxHr": r["max_hr"],
                "calories": r["calories"] or 0.0,
                "load": r["training_load"] or 0.0,
                "aerobicTe": r["aerobic_te"],
                "location": loc,
                "fastMile": fast_mile,
                "fast5k": fast_5k,
                "fast1k": fast_1k,
                "isPr": is_pr,
                "startHour": start_hour,
                "startTimeStr": start_time_str,
            }
        )

    vo2s = [{"date": r["date"], "year": r["date"][:4], "vo2": round(float(r["vo2_precise"]), 2)} for r in vo2_rows]

    # Identify meaningful years (>= 40 daily rows)
    year_counts: dict[str, int] = {}
    for d in dailies:
        year_counts[d["year"]] = year_counts.get(d["year"], 0) + 1
    years = sorted([y for y, c in year_counts.items() if c >= 40], reverse=True)

    run_sports = {"running", "treadmill_running", "track_running", "trail_running"}

    def compute_streak(sorted_dates: list[str]) -> tuple[int, str | None, str | None]:
        if not sorted_dates:
            return 0, None, None
        uniq = sorted(set(sorted_dates))
        best_len = 1
        best_s = uniq[0]
        best_e = uniq[0]
        cur_len = 1
        cur_s = uniq[0]
        prev_d = date.fromisoformat(uniq[0])
        for ds in uniq[1:]:
            d_obj = date.fromisoformat(ds)
            if (d_obj - prev_d).days == 1:
                cur_len += 1
            else:
                if cur_len > best_len:
                    best_len, best_s, best_e = cur_len, cur_s, prev_d.isoformat()
                cur_len = 1
                cur_s = ds
            prev_d = d_obj
        if cur_len > best_len:
            best_len, best_s, best_e = cur_len, cur_s, prev_d.isoformat()
        return best_len, best_s, best_e

    def summarize_scope(scope_key: str, d_list: list[dict[str, Any]], s_list: list[dict[str, Any]], a_list: list[dict[str, Any]], v_list: list[dict[str, Any]]) -> dict[str, Any]:
        acts_by_date: dict[str, list[dict[str, Any]]] = {}
        for a in a_list:
            acts_by_date.setdefault(a["date"], []).append(a)
        sleep_by_date = {s["date"]: s for s in s_list}
        daily_by_date = {d["date"]: d for d in d_list}

        def same_day_context(ds: str) -> str | None:
            day_acts = acts_by_date.get(ds)
            if not day_acts:
                return None
            top = max(day_acts, key=lambda x: (x["durSec"], x["distMiles"]))
            bits = [top["name"]]
            if top["distMiles"] >= 0.5:
                bits.append(f"{top['distMiles']:.1f} mi")
            if top["location"]:
                bits.append(top["location"])
            return " · ".join(bits)

        # Headline aggregates
        step_days = [d for d in d_list if d["steps"] is not None]
        total_steps = sum(d["steps"] for d in step_days)
        step_dist_miles = round(sum(d["stepDistM"] for d in d_list) / 1609.344, 1)
        if step_dist_miles <= 0 and total_steps > 0:
            step_dist_miles = round(total_steps * 0.00047, 1)
        total_floors = sum(d["floors"] for d in d_list if d["floors"] is not None)
        floors_elev_ft = round(sum(d["floorsM"] for d in d_list) * 3.28084, 0)
        total_act_elev_ft = round(sum(a["elevFt"] for a in a_list), 0)
        combined_elev_ft = floors_elev_ft + total_act_elev_ft
        everests = round(combined_elev_ft / 29032.0, 2)

        total_workouts = len(a_list)
        total_workout_hours = round(sum(a["durSec"] for a in a_list) / 3600.0, 1)
        total_workout_miles = round(sum(a["distMiles"] for a in a_list), 1)
        total_active_cals = int(round(sum(d["activeCals"] for d in d_list if d["activeCals"] is not None)))
        if total_active_cals == 0:
            total_active_cals = int(round(sum(a["calories"] for a in a_list)))

        valid_sleeps = [s for s in s_list if s["hours"] is not None and s["hours"] >= 1.5]
        total_sleep_hours = round(sum(s["hours"] for s in valid_sleeps), 1)
        avg_sleep_hours = round(total_sleep_hours / len(valid_sleeps), 2) if valid_sleeps else None

        rhr_vals = [d["rhr"] for d in d_list if d["rhr"] is not None]
        hrv_vals = [d["hrv"] for d in d_list if d["hrv"] is not None]
        avg_rhr = round(sum(rhr_vals) / len(rhr_vals), 1) if rhr_vals else None
        avg_hrv = round(sum(hrv_vals) / len(hrv_vals), 1) if hrv_vals else None

        peak_vo2_rec = max(v_list, key=lambda x: x["vo2"]) if v_list else None
        vo2_delta = round(v_list[-1]["vo2"] - v_list[0]["vo2"], 1) if len(v_list) >= 2 else None

        days_10k = [d["date"] for d in step_days if d["steps"] >= 10000]
        bb_100_days = sum(1 for d in d_list if d["bbMax"] is not None and d["bbMax"] >= 100)
        act_streak, act_streak_s, act_streak_e = compute_streak([a["date"] for a in a_list])
        step_streak, step_streak_s, step_streak_e = compute_streak(days_10k)

        # Top sports
        sport_agg: dict[str, dict[str, Any]] = {}
        for a in a_list:
            sp = a["sportLabel"]
            bucket = sport_agg.setdefault(sp, {"sport": sp, "count": 0, "hours": 0.0, "miles": 0.0, "calories": 0.0})
            bucket["count"] += 1
            bucket["hours"] += a["durSec"] / 3600.0
            bucket["miles"] += a["distMiles"]
            bucket["calories"] += a["calories"]
        top_sports = sorted(sport_agg.values(), key=lambda x: (x["hours"], x["count"]), reverse=True)[:5]
        for ts in top_sports:
            ts["hours"] = round(ts["hours"], 1)
            ts["miles"] = round(ts["miles"], 1)
            ts["calories"] = int(round(ts["calories"]))
            ts["sharePct"] = round(100.0 * ts["hours"] / total_workout_hours, 1) if total_workout_hours > 0 else 0.0

        # Passport / Locations
        loc_counts: dict[str, int] = {}
        for a in a_list:
            if a["location"]:
                loc_counts[a["location"]] = loc_counts.get(a["location"], 0) + 1
        passport_places = sorted(
            [{"name": k, "count": v} for k, v in loc_counts.items()],
            key=lambda x: x["count"],
            reverse=True,
        )
        home_city = passport_places[0]["name"] if passport_places else None

        # Monthly rhythm (Jan..Dec)
        monthly = [
            {"monthIdx": m, "steps": 0, "stepDays": 0, "workoutHours": 0.0, "workoutMiles": 0.0, "workouts": 0, "sleepSum": 0.0, "sleepN": 0, "hrvSum": 0.0, "hrvN": 0}
            for m in range(12)
        ]
        for d in d_list:
            b = monthly[d["month"]]
            if d["steps"] is not None:
                b["steps"] += d["steps"]
                b["stepDays"] += 1
            if d["hrv"] is not None:
                b["hrvSum"] += d["hrv"]
                b["hrvN"] += 1
        for s in valid_sleeps:
            b = monthly[s["month"]]
            b["sleepSum"] += s["hours"]
            b["sleepN"] += 1
        for a in a_list:
            b = monthly[a["month"]]
            b["workouts"] += 1
            b["workoutHours"] += a["durSec"] / 3600.0
            b["workoutMiles"] += a["distMiles"]
        monthly_out = []
        for b in monthly:
            monthly_out.append(
                {
                    "monthIdx": b["monthIdx"],
                    "steps": b["steps"],
                    "avgSteps": int(round(b["steps"] / b["stepDays"])) if b["stepDays"] else 0,
                    "workoutHours": round(b["workoutHours"], 1),
                    "workoutMiles": round(b["workoutMiles"], 1),
                    "workouts": b["workouts"],
                    "avgSleep": round(b["sleepSum"] / b["sleepN"], 2) if b["sleepN"] else None,
                    "avgHrv": round(b["hrvSum"] / b["hrvN"], 1) if b["hrvN"] else None,
                }
            )
        power_month = max(monthly_out, key=lambda x: (x["workoutHours"], x["steps"])) if monthly_out else None

        # Superlative Awards
        awards: dict[str, Any] = {}

        if step_days:
            ms = max(step_days, key=lambda d: d["steps"])
            awards["mostSteps"] = {
                "value": ms["steps"],
                "date": ms["date"],
                "miles": round(ms["stepDistM"] / 1609.344, 1) if ms["stepDistM"] else round(ms["steps"] * 0.00047, 1),
                "activeCals": int(round(ms["activeCals"])) if ms["activeCals"] else None,
                "context": same_day_context(ms["date"]),
            }

        floor_days = [d for d in d_list if d["floors"] is not None and d["floors"] > 0]
        if floor_days:
            mf = max(floor_days, key=lambda d: d["floors"])
            awards["mostFloors"] = {
                "value": mf["floors"],
                "feet": int(round(mf["floorsM"] * 3.28084)) if mf["floorsM"] else mf["floors"] * 10,
                "date": mf["date"],
                "context": same_day_context(mf["date"]),
            }

        if valid_sleeps:
            ls = max(valid_sleeps, key=lambda s: s["hours"])
            awards["longestSleep"] = {
                "hours": ls["hours"],
                "date": ls["date"],
                "bedtime": _fmt_clock_hour(ls["bedHour"]),
                "waketime": _fmt_clock_hour(ls["wakeHour"]),
                "score": ls["score"],
            }
            ss = min(valid_sleeps, key=lambda s: s["hours"])
            awards["shortestSleep"] = {
                "hours": ss["hours"],
                "date": ss["date"],
                "bedtime": _fmt_clock_hour(ss["bedHour"]),
                "waketime": _fmt_clock_hour(ss["wakeHour"]),
                "score": ss["score"],
            }
            scored_sleeps = [s for s in valid_sleeps if s["score"] is not None]
            if scored_sleeps:
                bs = max(scored_sleeps, key=lambda s: (s["score"], s["hours"]))
                awards["bestSleepScore"] = {
                    "score": bs["score"],
                    "hours": bs["hours"],
                    "deepPct": bs["deepPct"],
                    "remPct": bs["remPct"],
                    "date": bs["date"],
                }

        hrv_days = [d for d in d_list if d["hrv"] is not None]
        if hrv_days:
            bh = max(hrv_days, key=lambda d: d["hrv"])
            sl = sleep_by_date.get(bh["date"])
            awards["bestHrvNight"] = {
                "hrv": bh["hrv"],
                "date": bh["date"],
                "rhr": bh["rhr"],
                "sleepHours": sl["hours"] if sl else None,
            }

        rhr_days = [d for d in d_list if d["rhr"] is not None and d["rhr"] >= 30]
        if rhr_days:
            lr = min(rhr_days, key=lambda d: d["rhr"])
            awards["lowestRhrDay"] = {
                "rhr": lr["rhr"],
                "date": lr["date"],
                "hrv": lr["hrv"],
            }

        stress_days = [d for d in d_list if d["stress"] is not None and d["stress"] > 0]
        if stress_days:
            zd = min(stress_days, key=lambda d: d["stress"])
            awards["zenDay"] = {
                "stress": zd["stress"],
                "date": zd["date"],
                "bbMax": zd["bbMax"],
                "steps": zd["steps"],
            }
            cd = max(stress_days, key=lambda d: d["stress"])
            awards["chaoticDay"] = {
                "stress": cd["stress"],
                "date": cd["date"],
                "steps": cd["steps"],
                "context": same_day_context(cd["date"]),
            }

        # Fastest mile & 5K (running activities)
        run_acts = [a for a in a_list if a["sport"] in run_sports]
        mile_cands = [a for a in run_acts if a["fastMile"] is not None]
        if mile_cands:
            fm = min(mile_cands, key=lambda a: a["fastMile"])
            awards["fastestMile"] = {
                "seconds": round(fm["fastMile"], 1),
                "paceStr": _fmt_pace_sec(fm["fastMile"]),
                "date": fm["date"],
                "name": fm["name"],
                "location": fm["location"],
                "distMiles": fm["distMiles"],
            }
        else:
            # fallback: fastest average pace on any run >= 1.0 mi
            pace_cands = [a for a in run_acts if a["distMiles"] >= 1.0 and a["durSec"] >= 240]
            if pace_cands:
                fm = min(pace_cands, key=lambda a: a["durSec"] / a["distMiles"])
                sec_per_mi = fm["durSec"] / fm["distMiles"]
                awards["fastestMile"] = {
                    "seconds": round(sec_per_mi, 1),
                    "paceStr": _fmt_pace_sec(sec_per_mi),
                    "date": fm["date"],
                    "name": fm["name"],
                    "location": fm["location"],
                    "distMiles": fm["distMiles"],
                }

        k5_cands = [a for a in run_acts if a["fast5k"] is not None]
        if k5_cands:
            f5 = min(k5_cands, key=lambda a: a["fast5k"])
            awards["fastest5k"] = {
                "seconds": round(f5["fast5k"], 1),
                "timeStr": _fmt_hms(f5["fast5k"]),
                "paceStr": _fmt_pace_sec(f5["fast5k"] / 3.10686),
                "date": f5["date"],
                "name": f5["name"],
                "location": f5["location"],
            }

        if a_list:
            ld = max(a_list, key=lambda a: a["distMiles"])
            if ld["distMiles"] > 0:
                awards["longestDistance"] = {
                    "miles": ld["distMiles"],
                    "hours": ld["durHours"],
                    "date": ld["date"],
                    "name": ld["name"],
                    "sport": ld["sportLabel"],
                    "location": ld["location"],
                }
            lt = max(a_list, key=lambda a: a["durSec"])
            if lt["durSec"] > 0:
                awards["longestDuration"] = {
                    "hours": lt["durHours"],
                    "timeStr": _fmt_hms(lt["durSec"]),
                    "miles": lt["distMiles"],
                    "date": lt["date"],
                    "name": lt["name"],
                    "sport": lt["sportLabel"],
                    "location": lt["location"],
                }
            climb_cands = [a for a in a_list if a["elevFt"] >= 100]
            if climb_cands:
                bc = max(climb_cands, key=lambda a: a["elevFt"])
                awards["biggestClimb"] = {
                    "feet": int(bc["elevFt"]),
                    "miles": bc["distMiles"],
                    "date": bc["date"],
                    "name": bc["name"],
                    "sport": bc["sportLabel"],
                    "location": bc["location"],
                }
            hr_cands = [a for a in a_list if a["maxHr"] is not None and 120 <= a["maxHr"] <= 220]
            if hr_cands:
                rh = max(hr_cands, key=lambda a: a["maxHr"])
                awards["redlineHr"] = {
                    "maxHr": int(round(rh["maxHr"])),
                    "avgHr": int(round(rh["avgHr"])) if rh["avgHr"] else None,
                    "date": rh["date"],
                    "name": rh["name"],
                    "sport": rh["sportLabel"],
                }
            morning_acts = [a for a in a_list if a["startHour"] is not None and 4.0 <= a["startHour"] < 11.0]
            if morning_acts:
                eb = min(morning_acts, key=lambda a: a["startHour"])
                awards["earliestBird"] = {
                    "timeStr": eb["startTimeStr"],
                    "date": eb["date"],
                    "name": eb["name"],
                    "sport": eb["sportLabel"],
                }
            # Night owl: 7 PM -> 3:59 AM (shift 0..4 to 24..28)
            late_acts = []
            for a in a_list:
                sh = a["startHour"]
                if sh is not None and (sh >= 19.0 or sh < 4.0):
                    late_acts.append((sh + 24.0 if sh < 4.0 else sh, a))
            if late_acts:
                _, no = max(late_acts, key=lambda x: x[0])
                awards["nightOwl"] = {
                    "timeStr": no["startTimeStr"],
                    "date": no["date"],
                    "name": no["name"],
                    "sport": no["sportLabel"],
                }

            # Most Interesting / Memorable Workout scoring
            sport_counts: dict[str, int] = {}
            for a in a_list:
                sport_counts[a["sport"]] = sport_counts.get(a["sport"], 0) + 1
            max_dur = max((a["durSec"] for a in a_list), default=1.0) or 1.0
            max_dist = max((a["distMiles"] for a in a_list), default=1.0) or 1.0
            max_elev = max((a["elevFt"] for a in a_list), default=1.0) or 1.0
            max_load = max((a["load"] for a in a_list), default=1.0) or 1.0
            max_cal = max((a["calories"] for a in a_list), default=1.0) or 1.0

            scored_acts: list[tuple[float, list[str], dict[str, Any]]] = []
            for a in a_list:
                if a["durSec"] < 600:
                    continue
                score = 0.0
                reasons: list[str] = []
                sp_cnt = sport_counts.get(a["sport"], 1)
                if sp_cnt == 1 and len(a_list) >= 15:
                    score += 3.0
                    reasons.append(f"One-of-a-kind {a['sportLabel']}")
                elif sp_cnt <= 3 and len(a_list) >= 20:
                    score += 1.8
                    reasons.append(f"Rare {a['sportLabel']} ({sp_cnt}× all year)")

                if a["location"] and home_city and a["location"] != home_city:
                    loc_n = loc_counts.get(a["location"], 1)
                    if loc_n <= 4:
                        score += 2.2
                        reasons.append(f"Away in {a['location']}")
                    else:
                        score += 1.0
                        reasons.append(f"In {a['location']}")

                if a["elevFt"] >= 600:
                    e_ratio = a["elevFt"] / max_elev
                    score += 2.2 * e_ratio
                    if e_ratio >= 0.65:
                        reasons.append(f"{int(a['elevFt']):,} ft climbed")

                if a["load"] > 0 and a["load"] / max_load >= 0.78:
                    score += 2.4 * (a["load"] / max_load)
                    reasons.append(f"Massive load ({int(round(a['load']))})")

                if a["durSec"] / max_dur >= 0.75:
                    score += 2.0 * (a["durSec"] / max_dur)
                    reasons.append(f"{_fmt_hms(a['durSec'])} marathon effort")
                elif a["distMiles"] >= 8 and a["distMiles"] / max_dist >= 0.75:
                    score += 1.8 * (a["distMiles"] / max_dist)
                    reasons.append(f"{a['distMiles']:.1f} mi epic")

                if a["calories"] >= 800 and a["calories"] / max_cal >= 0.8:
                    score += 1.2
                    reasons.append(f"{int(round(a['calories'])):,} kcal burned")

                if a["isPr"]:
                    score += 1.5
                    reasons.append("Personal Record")

                if a["startHour"] is not None and (a["startHour"] < 5.5 or a["startHour"] >= 21.5):
                    score += 1.1
                    reasons.append(f"Wild hour ({a['startTimeStr']})")

                # Custom non-generic title boost
                low_name = a["name"].lower()
                if a["location"] and low_name not in {a["sportLabel"].lower(), f"{a['location'].lower()} {a['sportLabel'].lower()}", "running", "walking", "cycling", "strength"}:
                    score += 1.0

                if not reasons:
                    reasons.append(f"{a['sportLabel']} · {_fmt_hms(a['durSec'])}")
                scored_acts.append((score, reasons[:3], a))

            scored_acts.sort(key=lambda x: x[0], reverse=True)
            if scored_acts:
                top_items = []
                seen_dates: set[str] = set()
                for sc, reasons, a in scored_acts:
                    if a["date"] in seen_dates and len(top_items) >= 1:
                        continue
                    seen_dates.add(a["date"])
                    top_items.append(
                        {
                            "name": a["name"],
                            "sport": a["sportLabel"],
                            "date": a["date"],
                            "location": a["location"],
                            "miles": a["distMiles"],
                            "timeStr": _fmt_hms(a["durSec"]),
                            "elevFt": int(a["elevFt"]),
                            "calories": int(round(a["calories"])),
                            "maxHr": int(round(a["maxHr"])) if a["maxHr"] else None,
                            "load": int(round(a["load"])) if a["load"] else None,
                            "startTimeStr": a["startTimeStr"],
                            "why": " · ".join(reasons),
                        }
                    )
                    if len(top_items) >= 3:
                        break
                awards["mostInteresting"] = top_items[0]
                awards["standoutWorkouts"] = top_items

        # Dynamic Athlete Persona / Archetype (score competing archetypes so each year gets its true signature)
        morning_share = 0.0
        evening_share = 0.0
        timed_acts = [a for a in a_list if a["startHour"] is not None]
        if timed_acts:
            morning_share = sum(1 for a in timed_acts if a["startHour"] < 9.0) / len(timed_acts)
            evening_share = sum(1 for a in timed_acts if a["startHour"] >= 18.0 or a["startHour"] < 4.0) / len(timed_acts)
        unique_sports = len(sport_agg)
        unique_cities = len(passport_places)
        days_scale = max(1.0, len(d_list) / 365.0)
        annualized_miles = total_workout_miles / days_scale
        annualized_steps = total_steps / days_scale
        annualized_elev = combined_elev_ft / days_scale
        annualized_bb100 = bb_100_days / days_scale

        archetypes = [
            (
                unique_cities / 18.0,
                "The Passport Nomad",
                f"You logged workouts across {unique_cities} different locations — turning trips, trails, and new zip codes into your training ground.",
            ),
            (
                annualized_miles / 900.0 + (annualized_steps / 4_500_000.0) * 0.6,
                "The Mileage Juggernaut",
                f"{total_steps:,} steps and {total_workout_miles:,.0f} workout miles — you treated distance as a daily habit, not a special occasion.",
            ),
            (
                annualized_elev / 115_000.0,
                "The Summit Seeker",
                f"You climbed {int(combined_elev_ft):,} feet of stairs, trails, and mountains — {everests:.1f}× Mount Everest from sea level.",
            ),
            (
                (unique_sports / 11.0) + (0.25 if len(top_sports) >= 3 and top_sports[0]["sharePct"] < 55 else 0.0),
                "The Hybrid Explorer",
                f"Never boxed into one discipline: {unique_sports} distinct sports across {total_workouts} workouts, balancing endurance, strength, and adventure.",
            ),
            (
                (morning_share / 0.42),
                "The Dawn Patrol Engine",
                f"{int(round(morning_share * 100))}% of your workouts kicked off before 9:00 AM — stacking miles while the rest of the world hit snooze.",
            ),
            (
                (annualized_bb100 / 85.0) + (0.35 if (avg_hrv or 0) >= 65 else 0.0),
                "The Recovery Alchemist",
                f"{bb_100_days} mornings waking up at 100% Body Battery with a {avg_rhr or 0:.0f} bpm resting HR — you mastered the art of recharging hard.",
            ),
            (
                (max(act_streak, step_streak) / 22.0),
                "The Relentless Streak Machine",
                f"Unstoppable momentum: a {max(act_streak, step_streak)}-day unbroken streak anchored {len(days_10k)} ten-thousand-step days.",
            ),
        ]
        # Deterministic slight variety bonus for close ties using year's strongest normalized dimension
        best_arch = max(archetypes, key=lambda x: x[0])
        p_title, p_desc = best_arch[1], best_arch[2]

        traits = []
        if top_sports:
            traits.append(f"#1 Sport: {top_sports[0]['sport']}")
        if avg_rhr is not None:
            traits.append(f"Avg RHR {avg_rhr:.0f} bpm")
        if avg_hrv is not None:
            traits.append(f"Avg HRV {avg_hrv:.0f} ms")
        if unique_cities >= 2:
            traits.append(f"{unique_cities} Locations")

        # Fun Spotify-style real-world equivalents
        fun_facts: list[dict[str, str]] = []
        if step_dist_miles >= 50:
            us_pct = round(100.0 * step_dist_miles / 2790.0, 1)
            marathons = round(step_dist_miles / 26.2, 1)
            fun_facts.append(
                {
                    "tag": "Distance Equivalent",
                    "stat": f"{marathons:,.0f} Marathons",
                    "text": f"Your {total_steps:,} steps covered {step_dist_miles:,.0f} miles — {us_pct:.0f}% of a cross-country trek from NYC to Los Angeles.",
                }
            )
        if combined_elev_ft >= 1000:
            eiffels = round(combined_elev_ft / 1083.0, 1)
            fun_facts.append(
                {
                    "tag": "Vertical Ascent",
                    "stat": f"{everests:.1f}× Mt. Everest",
                    "text": f"{total_floors:,} flights of stairs + {int(total_act_elev_ft):,} ft of workout climb = {int(combined_elev_ft):,} ft vertical ({eiffels:,.0f} Eiffel Towers).",
                }
            )
        if total_sleep_hours >= 100:
            sleep_days = round(total_sleep_hours / 24.0, 1)
            pct_asleep = round(100.0 * total_sleep_hours / (max(1, len(valid_sleeps)) * 24.0), 1)
            fun_facts.append(
                {
                    "tag": "Time in Dreamland",
                    "stat": f"{sleep_days:,.1f} Full Days",
                    "text": f"You logged {total_sleep_hours:,.0f} hours of tracked sleep ({avg_sleep_hours:.2f} hrs/night) — about {pct_asleep:.1f}% of your tracked year.",
                }
            )
        if total_active_cals >= 5000:
            pizzas = int(round(total_active_cals / 285.0))
            fun_facts.append(
                {
                    "tag": "Active Energy",
                    "stat": f"{pizzas:,} Pizza Slices",
                    "text": f"You burned {total_active_cals:,} active calories above resting metabolism — enough energy to fuel {pizzas:,} New York slices.",
                }
            )
        if rhr_vals:
            avg_day_beats = int(round((sum(rhr_vals) / len(rhr_vals) + 18) * 1440))
            total_beats_m = round((avg_day_beats * len(rhr_vals)) / 1_000_000.0, 1)
            fun_facts.append(
                {
                    "tag": "Heartbeats Logged",
                    "stat": f"~{total_beats_m:.1f}M Beats",
                    "text": f"With a {avg_rhr:.1f} bpm resting average, your heart beat roughly {total_beats_m:.1f} million times across {len(rhr_vals)} tracked days.",
                }
            )

        return {
            "scope": scope_key,
            "headline": {
                "daysTracked": len(d_list),
                "totalSteps": total_steps,
                "stepDistanceMiles": step_dist_miles,
                "totalFloors": total_floors,
                "totalElevFt": int(combined_elev_ft),
                "everests": everests,
                "totalWorkouts": total_workouts,
                "totalWorkoutHours": total_workout_hours,
                "totalWorkoutMiles": total_workout_miles,
                "totalActiveCalories": total_active_cals,
                "totalSleepHours": total_sleep_hours,
                "avgSleepHours": avg_sleep_hours,
                "avgRhr": avg_rhr,
                "avgHrv": avg_hrv,
                "peakVo2": peak_vo2_rec["vo2"] if peak_vo2_rec else None,
                "peakVo2Date": peak_vo2_rec["date"] if peak_vo2_rec else None,
                "vo2Delta": vo2_delta,
                "daysHit10kSteps": len(days_10k),
                "battery100Days": bb_100_days,
                "longestActiveStreak": act_streak,
                "longestActiveStreakRange": [act_streak_s, act_streak_e] if act_streak_s else None,
                "longestStep10kStreak": step_streak,
                "longestStep10kStreakRange": [step_streak_s, step_streak_e] if step_streak_s else None,
            },
            "persona": {
                "title": p_title,
                "description": p_desc,
                "traits": traits,
            },
            "awards": awards,
            "topSports": top_sports,
            "passport": {
                "totalCities": unique_cities,
                "homeCity": home_city,
                "places": passport_places[:16],
            },
            "monthlyRhythm": monthly_out,
            "powerMonth": power_month,
            "funFacts": fun_facts,
        }

    by_year: dict[str, Any] = {}
    for y in years:
        by_year[y] = summarize_scope(
            y,
            [d for d in dailies if d["year"] == y],
            [s for s in sleeps if s["year"] == y],
            [a for a in acts if a["year"] == y],
            [v for v in vo2s if v["year"] == y],
        )
    by_year["all"] = summarize_scope("all", dailies, sleeps, acts, vo2s)

    return {
        "generatedAt": _now_iso(),
        "dbStats": get_db_stats(db_path),
        "years": years,
        "byYear": by_year,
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
