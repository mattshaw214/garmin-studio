# Garmin Studio

A local, privacy-first **5-year Garmin Connect analytics studio** powered by Garmin's official read-only **Garmin Connect Personal API** and backed by a local **SQLite** database (`data/garmin.db`).

Zero external Python packages (`pip install` not required) and zero external CDNs — everything runs locally on your machine and stays on your machine.

## What's Included

1. **RHR & HRV Explorer (`/`)**
   - 5 years of daily Resting Heart Rate and nightly HRV with 7-day / 30-day rolling trends and Garmin's shaded Balanced Baseline band.
   - Synchronized wheel/pinch zoom and box-zoom from **5 years down to 2 hours**.
   - **Automatic maximum granularity**: zooming to **≤ 7 days** (or clicking any day) automatically loads and caches Garmin's raw **2-minute Heart Rate** (~720 pts/day) and **5-minute overnight HRV** (~85–105 pts/night) directly onto the same time axis.

2. **Sleep Studio (`/sleep`)**
   - **Circadian Sleep Ribbon**: every night plotted from bedtime → wake time on a clock axis, color-coded by HRV, Sleep Score, or Sleep Stress, with 30-day rolling Bedtime, Midpoint, and Wake Time lines.
   - **Overnight Sleep Stress vs. Morning HRV**, **Sleep Stages (Deep/REM/Light)**, and **Deep% & REM% Drift** over 5 years.
   - **Personal HRV Dose-Response Curve**: scatter + binned mean/IQR + live Pearson *r* across Sleep Stress, Bedtime, Duration, and Deep Sleep.
   - **Year-over-Year Seasonal Fingerprint (`Jan → Dec`)** & **Day-of-Week Social Jetlag Fingerprint (`Mon → Sun`)**.

3. **Activities Lab (`/activities`)**
   - **Aerobic Efficiency Over 5 Years (Meters per Heartbeat)**: Grade-Adjusted Speed ÷ Avg HR with 30-day & 90-day long-term fitness curves.
   - **Training Load (42d Fitness CTL / 7d Fatigue ATL / Form TSB) vs. 30-Day HRV**.
   - **HR Zone Polarization Drift (`Z1 → Z5`)** by month (% share or absolute hours).
   - **Year-over-Year Cumulative Trajectory (`Jan 1 → Dec 31`)** in Miles, Hours, or Load.
   - **Annual Training Consistency Calendar Heatmap** + searchable activity log.

4. **Local SQLite Backup & Incremental Sync**
   - All raw and structured data is stored locally in `data/garmin.db`.
   - Whenever you reopen the site (or click **Sync New**), only new/recent days are fetched from Garmin and saved locally (~1 second).

---

## Install with Claude (Easiest)

Clone this repo and tell Claude Code / Cursor:

> *"Read `CLAUDE.md` and help me set up Garmin Studio with my Garmin account."*

Claude will create your local `.env`, walk you through generating your read-only Garmin Personal API key, pull your 5-year history into SQLite, and launch the dashboard.

---

## Manual Quick Start

**Requirements:** Python 3.10+ (standard library only).

1. **Clone the repo**
   ```bash
   git clone https://github.com/mattshaw214/garmin-studio.git
   cd garmin-studio
   ```

2. **Create your `.env` file**
   ```bash
   cp .env.example .env
   ```
   Then generate a read-only Personal API key in Garmin Connect Web:
   - Open **[https://connect.garmin.com/app/settings/personalApiToken](https://connect.garmin.com/app/settings/personalApiToken)**
   - Click **Create Key**, accept the terms, pick an expiration (e.g., 1 year), and copy the key (shown only once).
   - Paste it into `.env` right after `GARMIN_PERSONAL_API_KEY=` (no spaces or quotes).

3. **Pull your 5-year history into local SQLite**
   ```bash
   python3 fetch_garmin.py
   ```
   *(First run takes ~1–2 minutes. Later runs are incremental and take ~1 second.)*

4. **Launch the local dashboard**
   ```bash
   python3 server.py
   ```
   Open **[http://127.0.0.1:8765](http://127.0.0.1:8765)** in your browser.

### Optional CLI commands

```bash
# Pull only new/recent days into data/garmin.db
python3 fetch_garmin.py

# Force a full 5-year re-sync
python3 fetch_garmin.py --full

# Back up all available ~4 months of 2-min HR & 5-min HRV before Garmin's rolling retention ages them out
python3 fetch_garmin.py --backfill-intraday

# Run on a custom port
PORT=8766 python3 server.py
```

---

## Privacy

- Uses Garmin's official **read-only** Personal API — it cannot modify anything in your Garmin account.
- `.env`, `.garmin_token_cache.json`, and `data/` are excluded in `.gitignore` so your API key and health data stay strictly local.
