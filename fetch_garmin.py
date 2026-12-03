#!/usr/bin/env python3
"""
Garmin Connect Personal API client + SQLite sync tool.

Usage:
  python3 fetch_garmin.py                    # Incremental sync (only new/recent days -> data/garmin.db)
  python3 fetch_garmin.py --full             # Full 5-year sync -> data/garmin.db
  python3 fetch_garmin.py --backfill-intraday  # Backup all available 2-min HR & 5-min HRV days -> data/garmin.db
"""

from __future__ import annotations

import argparse
import json
import os
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import db

BASE_DIR = Path(__file__).resolve().parent
ENV_FILE = BASE_DIR / ".env"
TOKEN_CACHE_FILE = BASE_DIR / ".garmin_token_cache.json"
DATA_DIR = BASE_DIR / "data"

API_BASE = "https://personal.connectapi.garmin.com"
TOKEN_URL = f"{API_BASE}/personalapitoken-service/personal-api/personal-api-key/token"


def load_api_key() -> str:
    env_key = os.environ.get("GARMIN_PERSONAL_API_KEY", "").strip()
    if env_key:
        return env_key
    if ENV_FILE.exists():
        for line in ENV_FILE.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line or line.startswith("#"):
                continue
            if line.startswith("GARMIN_PERSONAL_API_KEY="):
                return line.split("=", 1)[1].strip().strip('"').strip("'")
    raise RuntimeError("GARMIN_PERSONAL_API_KEY not found in .env or environment.")


class GarminPersonalClient:
    def __init__(self) -> None:
        self._api_key = load_api_key()
        self._token: str | None = None
        self._token_fetched_at: float = 0.0
        self._load_cached_token()

    def _load_cached_token(self) -> None:
        if not TOKEN_CACHE_FILE.exists():
            return
        try:
            cached = json.loads(TOKEN_CACHE_FILE.read_text(encoding="utf-8"))
            fetched_at = float(cached.get("fetched_at", 0))
            token = cached.get("token", "")
            if token and (time.time() - fetched_at) < 20 * 3600:
                self._token = token
                self._token_fetched_at = fetched_at
        except Exception:
            pass

    def _save_cached_token(self) -> None:
        TOKEN_CACHE_FILE.write_text(
            json.dumps({"token": self._token, "fetched_at": self._token_fetched_at}),
            encoding="utf-8",
        )
        try:
            os.chmod(TOKEN_CACHE_FILE, 0o600)
        except OSError:
            pass

    def get_token(self, force_refresh: bool = False) -> str:
        if (
            not force_refresh
            and self._token
            and (time.time() - self._token_fetched_at) < 20 * 3600
        ):
            return self._token

        req = urllib.request.Request(
            TOKEN_URL,
            method="POST",
            headers={"Authorization": f"ApiKey {self._api_key}"},
        )
        with urllib.request.urlopen(req, timeout=30) as resp:
            raw = resp.read().decode("utf-8").strip()
            try:
                parsed = json.loads(raw)
                token = parsed.get("access_token") or parsed.get("token") or raw
            except Exception:
                token = raw

        self._token = token
        self._token_fetched_at = time.time()
        self._save_cached_token()
        return token

    def get_json(self, path: str, retries: int = 3) -> Any:
        url = f"{API_BASE}{path}"
        last_err: Exception | None = None
        for attempt in range(retries):
            token = self.get_token(
                force_refresh=(
                    attempt > 0
                    and isinstance(last_err, urllib.error.HTTPError)
                    and last_err.code == 401
                )
            )
            req = urllib.request.Request(
                url,
                headers={
                    "Authorization": f"Bearer {token}",
                    "Accept": "application/json",
                },
            )
            try:
                with urllib.request.urlopen(req, timeout=45) as resp:
                    body = resp.read().decode("utf-8").strip()
                    if not body:
                        return None
                    return json.loads(body)
            except urllib.error.HTTPError as e:
                last_err = e
                if e.code == 401 and attempt < retries - 1:
                    self._token = None
                    continue
                if e.code == 429 and attempt < retries - 1:
                    retry_after = e.headers.get("Retry-After") if e.headers else None
                    wait_s = float(retry_after) if retry_after and retry_after.isdigit() else 5.0 * (attempt + 1)
                    time.sleep(min(wait_s, 65.0))
                    continue
                if e.code in (404, 204):
                    return None
                raise
            except Exception as e:
                last_err = e
                if attempt < retries - 1:
                    time.sleep(1.0 * (attempt + 1))
                    continue
                raise
        if last_err:
            raise last_err
        return None

    def fetch_daily_summaries_range(self, start: date, end: date) -> list[dict[str, Any]]:
        path = (
            f"/usersummary-service/v2/dailysummaries"
            f"?startDate={start.isoformat()}&endDate={end.isoformat()}"
        )
        try:
            resp = self.get_json(path)
            if not resp:
                return []
            if isinstance(resp, dict) and isinstance(resp.get("data"), list):
                return resp["data"]
            if isinstance(resp, list):
                return resp
            return []
        except urllib.error.HTTPError as e:
            if e.code in (500, 400) and (end - start).days >= 1:
                mid = start + timedelta(days=(end - start).days // 2)
                return self.fetch_daily_summaries_range(
                    start, mid
                ) + self.fetch_daily_summaries_range(mid + timedelta(days=1), end)
            raise

    def fetch_hrv_summaries_range(self, start: date, end: date) -> list[dict[str, Any]]:
        path = f"/hrv-service/hrv/daily/{start.isoformat()}/{end.isoformat()}"
        try:
            resp = self.get_json(path)
            if not resp:
                return []
            if isinstance(resp, dict) and isinstance(resp.get("hrvSummaries"), list):
                return resp["hrvSummaries"]
            if isinstance(resp, list):
                return resp
            return []
        except urllib.error.HTTPError as e:
            if e.code in (500, 400) and (end - start).days >= 1:
                mid = start + timedelta(days=(end - start).days // 2)
                return self.fetch_hrv_summaries_range(
                    start, mid
                ) + self.fetch_hrv_summaries_range(mid + timedelta(days=1), end)
            if e.code == 404:
                return []
            raise

    def fetch_sleep_summaries_range(self, start: date, end: date) -> list[dict[str, Any]]:
        path = (
            f"/sleep-service/sleep/dailySleepSummariesByDate"
            f"?startDate={start.isoformat()}&endDate={end.isoformat()}"
        )
        try:
            resp = self.get_json(path)
            if not resp:
                return []
            if isinstance(resp, list):
                return resp
            if isinstance(resp, dict):
                for key in ("data", "sleepSummaries", "dailySleepDTOs"):
                    if isinstance(resp.get(key), list):
                        return resp[key]
            return []
        except urllib.error.HTTPError as e:
            if e.code in (500, 400) and (end - start).days >= 1:
                mid = start + timedelta(days=(end - start).days // 2)
                return self.fetch_sleep_summaries_range(
                    start, mid
                ) + self.fetch_sleep_summaries_range(mid + timedelta(days=1), end)
            if e.code == 404:
                return []
            raise

    def fetch_activities_page(self, start_idx: int, limit: int = 20) -> list[dict[str, Any]]:
        path = f"/activitylist-service/activities/search/activities?start={start_idx}&limit={limit}"
        try:
            resp = self.get_json(path)
            if isinstance(resp, list):
                return resp
            if isinstance(resp, dict) and isinstance(resp.get("data"), list):
                return resp["data"]
            return []
        except urllib.error.HTTPError as e:
            if e.code == 500 and limit > 5:
                half = max(5, limit // 2)
                left = self.fetch_activities_page(start_idx, half)
                if len(left) < half:
                    return left
                right = self.fetch_activities_page(start_idx + half, limit - half)
                return left + right
            raise

    def fetch_vo2max_range(self, start: date, end: date) -> list[dict[str, Any]]:
        path = f"/metrics-service/metrics/maxmet/daily/{start.isoformat()}/{end.isoformat()}"
        try:
            resp = self.get_json(path)
            if isinstance(resp, list):
                return resp
            if isinstance(resp, dict) and isinstance(resp.get("data"), list):
                return resp["data"]
            return []
        except urllib.error.HTTPError as e:
            if e.code in (500, 400) and (end - start).days >= 1:
                mid = start + timedelta(days=(end - start).days // 2)
                return self.fetch_vo2max_range(
                    start, mid
                ) + self.fetch_vo2max_range(mid + timedelta(days=1), end)
            if e.code == 404:
                return []
            raise

    def fetch_fitness_age(self, day_str: str) -> Any:
        try:
            return self.get_json(f"/fitnessage-service/fitnessage/v2/{day_str}?fullHistoryScan=true")
        except urllib.error.HTTPError as e:
            if e.code in (400, 404):
                return None
            raise

    def fetch_intraday_day_from_api(self, day_str: str) -> dict[str, Any]:
        """Fetch raw 2-min HR and 5-min overnight HRV for one day directly from Garmin."""
        hr_raw = None
        hrv_raw = None
        try:
            hr_raw = self.get_json(f"/wellness-service/wellness/dailyHeartRate?date={day_str}")
        except urllib.error.HTTPError as e:
            if e.code not in (400, 404):
                raise
        try:
            hrv_raw = self.get_json(f"/hrv-service/hrv/{day_str}")
        except urllib.error.HTTPError as e:
            if e.code not in (400, 404):
                raise

        hr_points: list[list[int]] = []
        hr_meta: dict[str, Any] = {}
        if isinstance(hr_raw, dict):
            hr_meta = {
                "restingHeartRate": hr_raw.get("restingHeartRate"),
                "minHeartRate": hr_raw.get("minHeartRate"),
                "maxHeartRate": hr_raw.get("maxHeartRate"),
                "lastSevenDaysAvgRestingHeartRate": hr_raw.get("lastSevenDaysAvgRestingHeartRate"),
                "startTimestampLocal": hr_raw.get("startTimestampLocal"),
                "endTimestampLocal": hr_raw.get("endTimestampLocal"),
            }
            for pair in hr_raw.get("heartRateValues") or []:
                if (
                    isinstance(pair, list)
                    and len(pair) >= 2
                    and pair[0] is not None
                    and pair[1] is not None
                    and pair[1] > 0
                ):
                    hr_points.append([int(pair[0]), int(pair[1])])

        hrv_points: list[list[Any]] = []
        hrv_meta: dict[str, Any] = {}
        if isinstance(hrv_raw, dict):
            summary = hrv_raw.get("hrvSummary") or {}
            hrv_meta = {
                "lastNightAvg": summary.get("lastNightAvg"),
                "weeklyAvg": summary.get("weeklyAvg"),
                "lastNight5MinHigh": summary.get("lastNight5MinHigh"),
                "status": summary.get("status"),
                "baseline": summary.get("baseline"),
                "sleepStartTimestampLocal": hrv_raw.get("sleepStartTimestampLocal"),
                "sleepEndTimestampLocal": hrv_raw.get("sleepEndTimestampLocal"),
            }
            for item in hrv_raw.get("hrvReadings") or []:
                val = item.get("hrvValue")
                ts_gmt = item.get("readingTimeGMT")
                ts_local = item.get("readingTimeLocal")
                if val is not None and (ts_gmt or ts_local):
                    ts_ms = _parse_garmin_gmt_ms(ts_gmt) if ts_gmt else None
                    hrv_points.append([ts_ms, ts_local, int(val)])

        return {
            "date": day_str,
            "hrMeta": hr_meta,
            "hrPoints": hr_points,
            "hrvMeta": hrv_meta,
            "hrvPoints": hrv_points,
        }


def _parse_garmin_gmt_ms(ts: str) -> int | None:
    if not ts:
        return None
    try:
        clean = ts.rstrip("Z")
        dt = datetime.fromisoformat(clean).replace(tzinfo=timezone.utc)
        return int(dt.timestamp() * 1000)
    except Exception:
        return None


def chunk_date_ranges(start: date, end: date, max_days: int) -> list[tuple[date, date]]:
    ranges: list[tuple[date, date]] = []
    cur = start
    while cur <= end:
        nxt = min(cur + timedelta(days=max_days - 1), end)
        ranges.append((cur, nxt))
        cur = nxt + timedelta(days=1)
    return ranges


def _five_years_ago(today: date, years: int = 5) -> date:
    try:
        return today.replace(year=today.year - years)
    except ValueError:
        return today - timedelta(days=365 * years)


def sync_to_sqlite(
    client: GarminPersonalClient | None = None,
    *,
    full: bool = False,
    years: int = 5,
    overlap_days: int = 3,
    verbose: bool = True,
) -> dict[str, Any]:
    """
    Incrementally sync only new/recent Garmin data into data/garmin.db.
    If the DB is empty or full=True, fetches the full `years` window.
    """
    db.init_db()
    if client is None:
        client = GarminPersonalClient()

    today = date.today()
    default_start = _five_years_ago(today, years)
    latest = db.get_latest_dates()

    if full or not latest["totalRows"]:
        rhr_start = default_start
        hrv_start = default_start
        mode = "full"
    else:
        max_rhr = date.fromisoformat(latest["maxRhrDate"]) if latest["maxRhrDate"] else default_start
        max_hrv = date.fromisoformat(latest["maxHrvDate"]) if latest["maxHrvDate"] else default_start
        rhr_start = max(default_start, min(today, max_rhr - timedelta(days=overlap_days)))
        hrv_start = max(default_start, min(today, max_hrv - timedelta(days=overlap_days)))
        mode = "incremental"

    if verbose:
        print(
            f"[sync:{mode}] RHR {rhr_start.isoformat()} -> {today.isoformat()} | "
            f"HRV {hrv_start.isoformat()} -> {today.isoformat()}",
            flush=True,
        )

    daily_upserted = 0
    for idx, (s, e) in enumerate(chunk_date_ranges(rhr_start, today, 60), 1):
        items = client.fetch_daily_summaries_range(s, e)
        daily_upserted += db.upsert_daily_summaries(items)
        if verbose:
            print(f"  [RHR chunk {idx}] {s} -> {e}: {len(items)} days", flush=True)
        if mode == "full":
            time.sleep(0.08)

    hrv_upserted = 0
    for idx, (s, e) in enumerate(chunk_date_ranges(hrv_start, today, 180), 1):
        items = client.fetch_hrv_summaries_range(s, e)
        hrv_upserted += db.upsert_hrv_summaries(items)
        if verbose:
            print(f"  [HRV chunk {idx}] {s} -> {e}: {len(items)} nights", flush=True)
        if mode == "full":
            time.sleep(0.08)

    # 3. Sleep summaries (full 5y if sleep_sessions is empty, else incremental from max_sleep - overlap)
    if full or not latest["sleepCount"]:
        sleep_start = default_start
        sleep_mode = "full"
    else:
        max_sleep = date.fromisoformat(latest["sleepMaxDate"]) if latest["sleepMaxDate"] else default_start
        sleep_start = max(default_start, min(today, max_sleep - timedelta(days=overlap_days)))
        sleep_mode = "incremental"

    sleep_chunks = chunk_date_ranges(sleep_start, today, 31)
    sleep_upserted = 0
    if verbose:
        print(f"[sync:{sleep_mode}] Sleep {sleep_start.isoformat()} -> {today.isoformat()} ({len(sleep_chunks)} chunks)", flush=True)
    for idx, (s, e) in enumerate(sleep_chunks, 1):
        items = client.fetch_sleep_summaries_range(s, e)
        sleep_upserted += db.upsert_sleep_sessions(items)
        if verbose and (sleep_mode == "incremental" or idx % 10 == 0 or idx == len(sleep_chunks)):
            print(f"  [Sleep {idx}/{len(sleep_chunks)}] {s} -> {e}: {len(items)} nights", flush=True)
        if sleep_mode == "full":
            time.sleep(0.25)

    # 4. Activities (full 5y if activities table is empty, else incremental until older than cutoff)
    if full or not latest["activityCount"]:
        act_cutoff = default_start.isoformat()
        act_mode = "full"
    else:
        max_act_d = date.fromisoformat(latest["activityMaxDate"]) if latest["activityMaxDate"] else default_start
        act_cutoff = max(default_start, max_act_d - timedelta(days=overlap_days)).isoformat()
        act_mode = "incremental"

    activities_upserted = 0
    page_start = 0
    page_limit = 20
    if verbose:
        print(f"[sync:{act_mode}] Activities down to {act_cutoff}", flush=True)
    while True:
        batch = client.fetch_activities_page(page_start, page_limit)
        if not batch:
            break
        in_range = [a for a in batch if (a.get("startTimeLocal") or "")[:10] >= act_cutoff]
        activities_upserted += db.upsert_activities(in_range)
        oldest_in_batch = min(
            ((a.get("startTimeLocal") or "9999-99-99")[:10] for a in batch),
            default="9999-99-99",
        )
        if verbose and (act_mode == "incremental" or (page_start // page_limit) % 10 == 0):
            print(
                f"  [Activities page {page_start // page_limit + 1}] got {len(batch)}, oldest={oldest_in_batch}, total_upserted={activities_upserted}",
                flush=True,
            )
        if len(batch) < page_limit or oldest_in_batch < act_cutoff:
            break
        page_start += page_limit
        if act_mode == "full":
            time.sleep(0.25)

    # 5. VO2 Max daily estimates (full 5y if vo2max_readings is empty, else incremental) + Fitness Age
    if full or not latest["vo2Count"]:
        vo2_start = default_start
        vo2_mode = "full"
    else:
        max_vo2 = date.fromisoformat(latest["vo2MaxDate"]) if latest["vo2MaxDate"] else default_start
        vo2_start = max(default_start, min(today, max_vo2 - timedelta(days=overlap_days)))
        vo2_mode = "incremental"

    vo2_chunks = chunk_date_ranges(vo2_start, today, 360)
    vo2_upserted = 0
    if verbose:
        print(f"[sync:{vo2_mode}] VO2 Max {vo2_start.isoformat()} -> {today.isoformat()} ({len(vo2_chunks)} chunks)", flush=True)
    for idx, (s, e) in enumerate(vo2_chunks, 1):
        items = client.fetch_vo2max_range(s, e)
        vo2_upserted += db.upsert_vo2max_readings(items)
        if verbose:
            print(f"  [VO2 Max {idx}/{len(vo2_chunks)}] {s} -> {e}: {len(items)} days", flush=True)
        if vo2_mode == "full":
            time.sleep(0.1)

    fitness_age_saved = 0
    try:
        fa_payload = client.fetch_fitness_age(today.isoformat())
        fitness_age_saved = db.upsert_fitness_age(fa_payload, today.isoformat())
    except Exception as e:
        if verbose:
            print(f"  [Fitness Age] skipped: {e}", flush=True)

    # 6. Also sync recent intraday days (from max(rhr_start, today - 14d) through today)
    # skipping any completed days already in SQLite
    intraday_start = max(rhr_start, today - timedelta(days=14))
    candidate_days: list[str] = []
    cur = intraday_start
    while cur <= today:
        candidate_days.append(cur.isoformat())
        cur += timedelta(days=1)

    missing_intraday = db.get_missing_intraday_dates(candidate_days)
    intraday_hr_saved = 0
    intraday_hrv_saved = 0
    if missing_intraday:
        client.get_token()
        with ThreadPoolExecutor(max_workers=4) as pool:
            futs = {pool.submit(client.fetch_intraday_day_from_api, d): d for d in missing_intraday}
            for fut in as_completed(futs):
                d = futs[fut]
                try:
                    payload = fut.result()
                    hr_n, hrv_n = db.upsert_intraday_day(payload)
                    intraday_hr_saved += hr_n
                    intraday_hrv_saved += hrv_n
                    if verbose:
                        print(f"  [Intraday {d}] saved {hr_n} HR pts, {hrv_n} HRV pts", flush=True)
                except Exception as e:
                    if verbose:
                        print(f"  [Intraday {d}] skipped: {e}", flush=True)

    now_iso = datetime.now(timezone.utc).isoformat()
    new_latest = db.get_latest_dates()
    db.set_sync_state(
        {
            "last_sync_at": now_iso,
            "last_daily_synced_date": new_latest["maxRhrDate"] or today.isoformat(),
            "last_hrv_synced_date": new_latest["maxHrvDate"] or today.isoformat(),
            "last_sleep_synced_date": new_latest["sleepMaxDate"] or today.isoformat(),
            "last_activity_synced_date": new_latest["activityMaxDate"] or today.isoformat(),
            "last_vo2_synced_date": new_latest["vo2MaxDate"] or today.isoformat(),
        }
    )

    stats = db.get_db_stats()
    return {
        "mode": mode,
        "rhrStart": rhr_start.isoformat(),
        "hrvStart": hrv_start.isoformat(),
        "sleepStart": sleep_start.isoformat(),
        "activityCutoff": act_cutoff,
        "vo2Start": vo2_start.isoformat(),
        "endDate": today.isoformat(),
        "dailyUpserted": daily_upserted,
        "hrvUpserted": hrv_upserted,
        "sleepUpserted": sleep_upserted,
        "activitiesUpserted": activities_upserted,
        "vo2Upserted": vo2_upserted,
        "fitnessAgeSaved": fitness_age_saved,
        "intradayDaysSynced": len(missing_intraday),
        "intradayHrSaved": intraday_hr_saved,
        "intradayHrvSaved": intraday_hrv_saved,
        "syncedAt": now_iso,
        "dbStats": stats,
    }


def backfill_available_intraday(
    client: GarminPersonalClient | None = None,
    max_lookback_days: int = 220,
    empty_streak_stop: int = 14,
    verbose: bool = True,
) -> dict[str, Any]:
    """
    Walk backwards from today and back up every available day of 2-min HR & 5-min HRV
    into SQLite before it rolls off Garmin's intraday retention window.
    Skips any completed day already stored in SQLite.
    """
    db.init_db()
    if client is None:
        client = GarminPersonalClient()
    client.get_token()

    today = date.today()
    consecutive_empty = 0
    days_fetched = 0
    days_skipped = 0
    total_hr = 0
    total_hrv = 0
    earliest_with_data: str | None = None

    # Fetch sequentially with gentle pacing so bulk backfill doesn't trip Garmin's rate limit
    offset = 0
    while offset < max_lookback_days and consecutive_empty < empty_streak_stop:
        d = (today - timedelta(days=offset)).isoformat()
        offset += 1
        missing = db.get_missing_intraday_dates([d])
        if missing:
            payload = client.fetch_intraday_day_from_api(d)
            hr_n, hrv_n = db.upsert_intraday_day(payload)
            days_fetched += 1
            total_hr += hr_n
            total_hrv += hrv_n
            if hr_n > 0 or hrv_n > 0:
                consecutive_empty = 0
                earliest_with_data = d
            else:
                consecutive_empty += 1
            if verbose:
                print(f"  [Backfill {d}] {hr_n} HR pts, {hrv_n} HRV pts", flush=True)
            time.sleep(0.35)
        else:
            days_skipped += 1
            cached = db.query_intraday_range([d])
            if cached["hrPoints"] or cached["hrvPoints"]:
                consecutive_empty = 0
                earliest_with_data = d
            else:
                consecutive_empty += 1

    return {
        "daysFetched": days_fetched,
        "daysAlreadyBackedUp": days_skipped,
        "totalHrPtsAdded": total_hr,
        "totalHrvPtsAdded": total_hrv,
        "earliestWithIntradayData": earliest_with_data,
        "dbStats": db.get_db_stats(),
    }


def main() -> None:
    parser = argparse.ArgumentParser(description="Sync Garmin RHR & HRV data to local SQLite DB.")
    parser.add_argument("--full", action="store_true", help="Force full 5-year sync.")
    parser.add_argument(
        "--backfill-intraday",
        action="store_true",
        help="Backfill all currently available intraday 2-min HR & 5-min HRV into SQLite.",
    )
    args = parser.parse_args()

    res = sync_to_sqlite(full=args.full)
    print("\nSync result:", json.dumps(res, indent=2))
    if args.backfill_intraday:
        print("\nBackfilling available intraday history into SQLite...")
        bf = backfill_available_intraday()
        print("\nIntraday backfill result:", json.dumps(bf, indent=2))


if __name__ == "__main__":
    main()
