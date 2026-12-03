# CLAUDE.md — Setup Guide for AI Coding Agents

This repository is **Garmin Studio**, a zero-dependency local Python + SQLite web app that pulls up to 5 years of personal data from the official **Garmin Connect Personal API** (read-only) and visualizes long-term trends across **RHR & HRV**, **Sleep**, **Activities**, **VO2 Max**, and **Garmin Wrapped**.

## Security & Privacy Rules (MUST FOLLOW)

- **Never ask the user to paste their API key into chat.** Create `.env` (copied from `.env.example`), tell them the path, and have them paste their key directly after `GARMIN_PERSONAL_API_KEY=` and save.
- **Never print or log the contents of `.env` or `.garmin_token_cache.json`.** Verify presence by checking key length (`bool(key)`) only.
- **Never commit `.env`, `.garmin_token_cache.json`, or `data/`** (already excluded in `.gitignore`).

## Step-by-Step Installation for a New User

1. **Check Python 3** (no `pip install` needed — uses Python 3 standard library only, and `static/echarts.min.js` is already bundled):
   ```bash
   python3 --version
   ```

2. **Create `.env` from `.env.example`** (if `.env` doesn't exist):
   ```bash
   cp .env.example .env
   ```

3. **Guide the user to create their read-only Garmin Connect Personal API key:**
   - Sign in to Garmin Connect Web and open: `https://connect.garmin.com/app/settings/personalApiToken`
   - Click **Create Key**, accept the terms, pick an expiration (e.g., 1 year), and click **Create**.
   - Copy the key immediately (Garmin shows it only once).
   - Paste it into `.env` right after `GARMIN_PERSONAL_API_KEY=` (no spaces or quotes) and save.

4. **Pull 5 years of data into local SQLite (`data/garmin.db`):**
   ```bash
   python3 fetch_garmin.py
   ```
   - Takes ~1–2 minutes on the first run (pulls 5 years of daily RHR, nightly HRV summaries, nightly sleep sessions, and all activities, plus recent intraday 2-min HR & 5-min HRV).
   - Subsequent runs are **incremental** (~1 second — only fetches new/recent days with a 3-day overlap).

5. **Start the local web server:**
   ```bash
   python3 server.py
   ```
   - Serves on `http://127.0.0.1:8765` (override with `PORT=8766 python3 server.py`).
   - Open these five pages:
     - `http://127.0.0.1:8765/` — **RHR & HRV** (5-year overview + zoom down to 2-minute HR and 5-minute overnight HRV)
     - `http://127.0.0.1:8765/sleep` — **Sleep Studio** (Circadian rhythm ribbon, Sleep Stress vs HRV, personal HRV dose-response curve, YoY seasonal overlay, social jetlag)
     - `http://127.0.0.1:8765/activities` — **Activities Lab** (Aerobic efficiency in meters/heartbeat, CTL/ATL/TSB training load vs HRV, HR zone polarization drift, YoY cumulative race, consistency calendar)
     - `http://127.0.0.1:8765/vo2max` — **VO2 Max Studio** (Decimal-precision VO2 Max trajectory with ACSM bands, zoom-synced CTL/RHR/HRV/efficiency overlays, YoY seasonal fingerprint, monthly ΔVO2 velocity vs training dose, VDOT race equivalents, and Garmin Fitness Age levers)
     - `http://127.0.0.1:8765/wrapped` — **Garmin Wrapped** (Spotify-Wrapped-style year-in-review per year + 5-Year Era, tap-through Story Mode reel, superlative awards, Most Interesting Workouts, Top Sports, Training Passport, and real-world equivalents)

6. **Optional — Archive all available high-res intraday data (~4 months):**
   Garmin's Personal API only retains 2-minute HR and 5-minute HRV readings for roughly the most recent ~4 months. To back up all currently available intraday days into SQLite before they age out:
   ```bash
   python3 fetch_garmin.py --backfill-intraday
   ```

## Architecture Overview

- `db.py` — SQLite schema (`data/garmin.db`, WAL mode), upserts, and analytics payload builders (`daily_metrics`, `intraday_hr`, `intraday_hrv`, `intraday_days_fetched`, `sleep_sessions`, `activities`, `vo2max_readings`, `fitness_age_snapshots`, `sync_state`).
- `fetch_garmin.py` — Garmin Connect Personal API client (`ApiKey` -> 24h Bearer token cached in `.garmin_token_cache.json`), incremental & full sync, and rate-limited intraday backfill.
- `server.py` — Multi-threaded local HTTP server serving static pages, SQLite-backed JSON endpoints (`/api/summary`, `/api/sleep`, `/api/activities`, `/api/vo2max`, `/api/wrapped`, `/api/intraday`, `/api/sync`, `/api/db-stats`). Opening any page automatically runs a non-blocking incremental sync (`POST /api/sync`) so new data is pulled and saved automatically.
- `index.html`, `sleep.html`, `activities.html`, `vo2max.html`, `wrapped.html` — Interactive ECharts dashboards (zero build step, zero external CDN dependencies).
