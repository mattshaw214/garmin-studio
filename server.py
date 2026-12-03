#!/usr/bin/env python3
"""
Local HTTP server for the Garmin 5-Year RHR & HRV Explorer (backed by SQLite data/garmin.db).

Endpoints:
  GET  /              -> index.html
  GET  /api/summary   -> full daily RHR & HRV timeline + rolling trends + SQLite stats (from data/garmin.db)
  GET  /api/intraday  -> 2-min HR & 5-min HRV for [start, end]; reads from SQLite, fetches only missing days
                         from Garmin and persists them to SQLite
  GET/POST /api/sync  -> incremental sync (only fetches new/recent days since last DB date and saves to SQLite)
  GET  /api/db-stats  -> SQLite backup statistics
"""

from __future__ import annotations

import json
import mimetypes
import os
import socketserver
import sys
import threading
import urllib.parse
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import date, datetime, timedelta, timezone
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import db
from fetch_garmin import BASE_DIR, DATA_DIR, GarminPersonalClient, sync_to_sqlite

STATIC_DIR = BASE_DIR / "static"
CLIENT_LOCK = threading.Lock()
SYNC_LOCK = threading.Lock()
_CLIENT: GarminPersonalClient | None = None


def get_client() -> GarminPersonalClient:
    global _CLIENT
    with CLIENT_LOCK:
        if _CLIENT is None:
            _CLIENT = GarminPersonalClient()
        return _CLIENT


def parse_iso_date(value: str) -> date:
    return date.fromisoformat(value.strip())


def fetch_intraday_range(start_str: str, end_str: str) -> dict[str, Any]:
    start_d = parse_iso_date(start_str)
    end_d = parse_iso_date(end_str)
    if end_d < start_d:
        start_d, end_d = end_d, start_d
    if (end_d - start_d).days > 14:
        start_d = end_d - timedelta(days=14)

    # Include +1 day because overnight HRV starting late on day D is indexed under calendarDate D+1
    today = date.today()
    fetch_end = min(end_d + timedelta(days=1), today)
    days_to_fetch: list[str] = []
    cur = start_d
    while cur <= fetch_end:
        days_to_fetch.append(cur.isoformat())
        cur += timedelta(days=1)

    missing_days = db.get_missing_intraday_dates(days_to_fetch)
    errors: list[str] = []
    fetched_from_api = 0

    if missing_days:
        client = get_client()
        with CLIENT_LOCK:
            client.get_token()

        with ThreadPoolExecutor(max_workers=4) as pool:
            futs = {pool.submit(client.fetch_intraday_day_from_api, d): d for d in missing_days}
            for fut in as_completed(futs):
                d = futs[fut]
                try:
                    payload = fut.result()
                    db.upsert_intraday_day(payload)
                    fetched_from_api += 1
                except Exception as e:
                    errors.append(f"{d}: {e}")

    stored = db.query_intraday_range(days_to_fetch)
    return {
        "start": start_d.isoformat(),
        "end": end_d.isoformat(),
        "hrCount": len(stored["hrPoints"]),
        "hrvCount": len(stored["hrvPoints"]),
        "hrPoints": stored["hrPoints"],
        "hrvPoints": stored["hrvPoints"],
        "dayMeta": stored["dayMeta"],
        "fetchedFromApi": fetched_from_api,
        "servedFromSqlite": len(days_to_fetch) - fetched_from_api,
        "errors": errors,
    }


def run_incremental_sync(force: bool = False, min_interval_seconds: int = 60) -> dict[str, Any]:
    with SYNC_LOCK:
        if not force:
            state = db.get_sync_state()
            last_sync = state.get("last_sync_at")
            if last_sync:
                try:
                    last_dt = datetime.fromisoformat(last_sync)
                    elapsed = (datetime.now(timezone.utc) - last_dt).total_seconds()
                    if elapsed < min_interval_seconds:
                        return {
                            "skipped": True,
                            "reason": f"Synced {int(elapsed)}s ago",
                            "dbStats": db.get_db_stats(),
                        }
                except Exception:
                    pass

        client = get_client()
        result = sync_to_sqlite(client, full=False, verbose=False)
        result["skipped"] = False
        return result


class GarminHandler(BaseHTTPRequestHandler):
    def log_message(self, format: str, *args: Any) -> None:
        sys.stderr.write(f"[server] {self.address_string()} - {format % args}\n")

    def _send_json(self, data: Any, status: int = 200) -> None:
        body = json.dumps(data).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _send_file(self, path: Path) -> None:
        if not path.exists() or not path.is_file():
            self.send_error(HTTPStatus.NOT_FOUND, "Not found")
            return
        ctype, _ = mimetypes.guess_type(str(path))
        if not ctype:
            ctype = "application/octet-stream"
        data = path.read_bytes()
        self.send_response(HTTPStatus.OK)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        if path.suffix in (".js", ".css"):
            self.send_header("Cache-Control", "public, max-age=86400")
        else:
            self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(data)

    def _handle_sync(self, qs: dict[str, list[str]]) -> None:
        force_val = (qs.get("force") or ["0"])[0].lower() in ("1", "true", "yes")
        try:
            result = run_incremental_sync(force=force_val)
            self._send_json(result, 200)
        except Exception as e:
            self._send_json({"error": str(e)}, 500)

    def do_POST(self) -> None:
        parsed = urllib.parse.urlparse(self.path)
        qs = urllib.parse.parse_qs(parsed.query)
        if parsed.path == "/api/sync":
            self._handle_sync(qs)
            return
        self.send_error(HTTPStatus.NOT_FOUND, "Not found")

    def do_GET(self) -> None:
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path
        qs = urllib.parse.parse_qs(parsed.query)

        if path in ("/", "/index.html"):
            self._send_file(BASE_DIR / "index.html")
            return

        if path in ("/sleep", "/sleep.html"):
            self._send_file(BASE_DIR / "sleep.html")
            return

        if path in ("/activities", "/activities.html"):
            self._send_file(BASE_DIR / "activities.html")
            return

        if path in ("/vo2max", "/vo2max.html"):
            self._send_file(BASE_DIR / "vo2max.html")
            return

        if path in ("/wrapped", "/wrapped.html"):
            self._send_file(BASE_DIR / "wrapped.html")
            return

        if path == "/api/summary":
            try:
                payload = db.build_summary_payload()
                self._send_json(payload, 200)
            except Exception as e:
                self._send_json({"error": str(e)}, 500)
            return

        if path == "/api/sleep":
            try:
                payload = db.build_sleep_payload()
                self._send_json(payload, 200)
            except Exception as e:
                self._send_json({"error": str(e)}, 500)
            return

        if path == "/api/activities":
            try:
                payload = db.build_activities_payload()
                self._send_json(payload, 200)
            except Exception as e:
                self._send_json({"error": str(e)}, 500)
            return

        if path == "/api/vo2max":
            try:
                payload = db.build_vo2max_payload()
                self._send_json(payload, 200)
            except Exception as e:
                self._send_json({"error": str(e)}, 500)
            return

        if path == "/api/wrapped":
            try:
                payload = db.build_wrapped_payload()
                self._send_json(payload, 200)
            except Exception as e:
                self._send_json({"error": str(e)}, 500)
            return

        if path == "/api/intraday":
            start_s = (qs.get("start") or [""])[0]
            end_s = (qs.get("end") or [""])[0]
            if not start_s or not end_s:
                self._send_json({"error": "Missing start or end query parameter (YYYY-MM-DD)."}, 400)
                return
            try:
                payload = fetch_intraday_range(start_s, end_s)
                self._send_json(payload, 200)
            except Exception as e:
                self._send_json({"error": str(e)}, 500)
            return

        if path == "/api/sync":
            self._handle_sync(qs)
            return

        if path == "/api/db-stats":
            try:
                self._send_json(db.get_db_stats(), 200)
            except Exception as e:
                self._send_json({"error": str(e)}, 500)
            return

        if path.startswith("/static/"):
            rel = path[len("/static/") :]
            target = (STATIC_DIR / rel).resolve()
            if str(target).startswith(str(STATIC_DIR.resolve())):
                self._send_file(target)
                return

        if path.startswith("/data/"):
            rel = path[len("/data/") :]
            target = (DATA_DIR / rel).resolve()
            if str(target).startswith(str(DATA_DIR.resolve())):
                self._send_file(target)
                return

        self.send_error(HTTPStatus.NOT_FOUND, "Not found")


class FastThreadingHTTPServer(ThreadingHTTPServer):
    allow_reuse_address = True

    def server_bind(self) -> None:
        socketserver.TCPServer.server_bind(self)
        host, port = self.server_address[:2]
        self.server_name = str(host)
        self.server_port = int(port)


def main() -> None:
    db.init_db()
    stats = db.get_db_stats()
    if stats["dailyRows"] == 0:
        db.migrate_existing_json_to_sqlite()
        stats = db.get_db_stats()

    port = int(os.environ.get("PORT", "8765"))
    host = "127.0.0.1"
    server = FastThreadingHTTPServer((host, port), GarminHandler)
    print(
        f"Garmin RHR & HRV Explorer running at http://{host}:{port} "
        f"(SQLite: {stats['rhrDays']} RHR days, {stats['hrvNights']} HRV nights, "
        f"{stats['intradayHrPoints']} HR pts, {stats['intradayHrvPoints']} HRV pts)",
        flush=True,
    )
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nShutting down...")
        server.server_close()


if __name__ == "__main__":
    main()
