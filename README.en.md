# 尾久 SKYLEDGER · TOKYO

[繁體中文](README.md) · [日本語](README.ja.md) · **English**

A personal project that records and visualises aircraft data picked up by a home receiver in Oku, Tokyo. A home ADS-B receiver pulls aircraft data, history is stored in MySQL, and a Django + DRF + gunicorn backend API + web dashboard visualises it — with a real-time push notification when an HKE flight enters the area.

https://flight.connie.hk/

# Tech stack
- Frontend
 HTML · CSS · vanilla JS · Three.js · Leaflet (all self-hosted/vendored — zero third-party executable JS)
- Backend
Python 3.14 · Django 5 · DRF · gunicorn
- Database
MySQL · PyMySQL
- Receiver
Raspberry Pi · dump1090 / readsb / tar1090
- Deploy
macOS launchd · gunicorn · whitenoise
- Notifications
push.connie.hk (HMAC)


Local ADS-B aircraft-pass recorder (receiver mode) + Django web stack.

## screenshot
*FrontPage*

![Demo screenshot](https://flight.connie.hk/static/img/screenshot_01_resize.png)

*Map*

![Demo screenshot](https://flight.connie.hk/static/img/screenshot_02_resize.png)

*rawdata*

![Demo screenshot](https://flight.connie.hk/static/img/screenshot_03_resize.png)


*stats*

![Demo screenshot](https://flight.connie.hk/static/img/screenshot_04_resize.png)

## Features

- Fetches tar1090 `aircraft.json` every 60 seconds
- Auto-fills `registration / country / aircraft_type` every 3 minutes
- `operator` is filled via two paths
  - first inferred from the flight prefix (e.g. `HKE`)
  - then, for matching aircraft, the real operator is pulled from the FR24 aircraft page
- Web dashboard (SKYLEDGER radar theme), multiple pages:
  - `/`: home — recent contacts + today's operator groups + 4 stat tiles (PEAK ALT links into that highest-altitude aircraft)
  - `/details`: historical aircraft-contact search / filter (operator · type · **category (CAT)** · route · country · altitude) + sort. CAT groups the ADS-B emitter category (planes / helicopters / gliders / balloons / parachutes / ultralights / drones / space vehicles / ground vehicles / obstacles / unclassified). Days older than the oldest raw row still on disk (normally anything outside the 30-day retention window) are rebuilt from `aircraft_passes` automatically, so old days stay searchable — except when `sightings_raw` is empty, where there is no floor to compare against and the fallback doesn't kick in
  - `/stats`: 7-day daily flights, last-24h hourly histogram, **last-30-day weekday × hour heatmap**, TOP 10 (type / operator / from / to / **ICAO**, 7-day + all-DB), peak altitude, busiest hour; **all-time records** (fastest, longest-lingering pass, busiest single day), **year-long calendar heatmap** (daily pass count, ~53 weeks), **heading compass** (last-7-day tracks bucketed into 16 points), **fastest TOP 10**, **ground-speed distribution histogram**; **long-window section**: cumulative unique-ICAO discovery curve, peak-altitude distribution histogram, rare-finds list (ICAOs seen only 1–2 times). The snapshot time is shown at the top of the page. Daily / hourly charts only cover **complete periods** (the histogram counts back 7 days from yesterday; the 24h chart shows 24 complete hours) so a partial period doesn't look like a crash to zero. The old `/discover` URL 301-redirects here
  - `/map`: live map, tar1090 live positions, FR24-style smooth movement, click for a detailed popup (`/api/live` has a 1-second TTL cache so N clients share one fetch)
  - `/aircraft/<hex>/`: single-aircraft history (aggregate stats, daily appearances, **SVG speed·altitude dual-axis profile chart**, pass log with per-pass FROM / TO + **speed range**, planespotters photo, enrichment data-freshness badge) — click an aircraft from `/`, `/details`, `/map`. The old `/aircraft?icao=` URL auto-redirects
  - `/about`: receiver status + uptime + records today + feed health
  - `/api/health`: monitoring endpoint (200 if DB ok, 503 if dead)
- Category emoji sprinkled before the ICAO: 🚁 helicopter (A7), 🪁 glider (B1), 🎈 balloon / UAV (B2/B6), 🚗 ground vehicle (C\*); airliners left blank to avoid noise
- Three-language i18n (Traditional Chinese / Japanese / English): Django gettext + .po + JavaScriptCatalog (`/about/` fully swapped, other pages still on the legacy STRINGS dict during the transition)
- Django built-in auth + custom login template (`/accounts/login/`; old `/login` 301-redirects)
- Any aircraft the receiver can pick up is treated as "received at home"
- Push rules (`/push-rules/`, editable after login): match by callsign / icao / registration / type / route / country prefix; a push fires when a match is enriched (once per aircraft per day, deduped). Default is HKE / Hong Kong Express (`HKE confirm: <flight no> | <reg> | <from>>HKG`)
- **Helicopter-cluster incident alert**: when several helicopters cluster in a small area (usually meaning a nearby incident/disaster — news + police/fire helicopters gather) → a live warning banner + range circle + member highlight on `/map`, plus a push (you get it even without the map open). Thresholds (count / radius / cooldown) are tunable at `/admin/web/siteconfig/`, with `push_log`-based cooldown dedup; on/off lives in the `/push-rules/` "System alerts" section
- **Feed watchdog**: checks `MAX(sightings_raw.seen_at)` every 15 minutes; if there's no update for over an hour, pushes an alert naming which of DB / tar1090 went down
- Writes to MySQL
- Auto-runs via macOS launchd

## Data sources

- tar1090 JSON endpoint: `http://192.168.x.x:8080/data/aircraft.json`
- tar1090 aircraft page: `http://192.168.x.x:8080/?icao=<HEX>`
- Receiver: `192.168.x.x`

## Configuration

```bash
cp src/config.example.json src/config.json
# Edit src/config.json: source.aircraft_json_url (real tar1090 URL),
#                     mysql.password, push.secret,
#                     django.secret_key (generate randomly with the command below),
#                     django.debug, django.allowed_hosts
.venv/bin/python -c "from django.core.management.utils import get_random_secret_key; print(get_random_secret_key())"
```

MySQL runs from the repo's `compose.yaml` (MySQL 8.4, container `plane-history-mysql-1`, listening on `127.0.0.1:3308` only, restarts by itself after a reboot). The password files live in `secrets/`, which is not in git:

```bash
mkdir -m 700 secrets
# mysql_password must match mysql.password in src/config.json
python3 -c "import json; print(json.load(open('src/config.json'))['mysql']['password'], end='')" > secrets/mysql_password
openssl rand -base64 32 > secrets/mysql_root_password
docker compose up -d
```

## Quick start

```bash
# 1. venv + Django
brew install python@3.14
python3.14 -m venv .venv
.venv/bin/pip install -r requirements.txt
.venv/bin/playwright install chromium

# 2. fake-initial (attach to the existing MySQL tables without re-creating them)
.venv/bin/python manage.py migrate --fake-initial
.venv/bin/python manage.py createsuperuser

# 3. try a pipeline run
.venv/bin/python manage.py ingest_pipeline
.venv/bin/python manage.py browser_bulk_backfill
.venv/bin/python manage.py healthcheck_alert
.venv/bin/python manage.py refresh_stats_cache
```

## Auto-run (launchd · 6 plists)

```bash
cp com.connie.plane-history.{web,ingest,backfill,healthcheck,stats-cache,maintenance}.plist ~/Library/LaunchAgents/
for L in web ingest backfill healthcheck stats-cache maintenance; do
  launchctl bootstrap gui/$(id -u) ~/Library/LaunchAgents/com.connie.plane-history.$L.plist
done
```

| Plist | What | Schedule |
|---|---|---|
| `.web` | gunicorn `:8765` (`0.0.0.0` bind, reachable on LAN) | KeepAlive |
| `.ingest` | `manage.py ingest_pipeline`, 7-step sequential | StartInterval=60 |
| `.backfill` | `manage.py browser_bulk_backfill` | StartInterval=180 |
| `.healthcheck` | `manage.py healthcheck_alert` | StartInterval=900 |
| `.stats-cache` | precomputes persistent `/api/stats` + `/api/discover` snapshots | StartInterval=3600 |
| `.maintenance` | `manage.py daily_maintenance`: log rotation + MySQL backup + VRS route update | daily 04:30 |

The sequence inside `ingest_pipeline`:

1. `manage.py ingest` (subprocess-wraps `src/ingest.py --once`)
2. `manage.py enrich_registry`
3. `manage.py backfill_reg_browser` (fault-tolerant, continues on non-zero rc)
4. `manage.py enrich_operator`
5. `manage.py build_passes`
6. `src/archive_raw.py` (fault-tolerant, continues on non-zero rc): archives each finished UTC day of `sightings_raw` to `data/raw-archive/sightings-YYYY-MM-DD.jsonl.gz` (at most 3 days per run)
7. `src/prune_raw.py` (fault-tolerant, continues on non-zero rc): drops `sightings_raw` older than 30 days, but never a day that has not been archived

After the 7 steps it also runs the helicopter-cluster alert (`query_live` snapshot → detect → cooldown dedup → push), independently of the steps above.

`browser_bulk_backfill.py` fills:
- `registration`
- `country`
- `aircraft_type` (e.g. `A21N`, `B77W`)
- `operator`

Rules:
- `registration / country / aircraft_type` are filled first
- `operator` is pulled from the FR24 aircraft page for matching aircraft
- country is localised to Chinese where possible (e.g. `台灣`, `新加坡`, `加拿大`, `盧森堡`, `馬來西亞`)

## Key management commands

- `manage.py ingest`: fetches tar1090 `aircraft.json` into `sightings_raw`, and pushes to `push.connie.hk` when a callsign matches a broadcast rule (HKE/UO) and the registry already has the enriched registration. Checks before writing (`src/feed_filters.py`): if the `now` in `aircraft.json` is more than 120 seconds off the local clock (a frozen receiver JSON), nothing is written that round and it exits 1; aircraft with no message for over 60 seconds are skipped; altitude and speed outside a plausible range (speed > 800 kt) are stored as NULL, while `raw_json` keeps the original values
- `manage.py ingest_pipeline`: the 7-step sequence (listed above) + the helicopter-cluster push
- `manage.py enrich_registry`: prefix/country fallback enrichment
- `manage.py backfill_reg_browser`: browser-based REG backfill (quick source)
- `manage.py browser_bulk_backfill`: Playwright bulk backfill — sweeps ICAOs missing `registration / country / aircraft_type / operator` and writes them back; after filling, if it's HKE / Hong Kong Express and the callsign was broadcast, sends an `HKE confirm` push (once a day)
- `manage.py enrich_operator`: fills operator / operator_country by flight prefix (won't overwrite a browser/FR24-filled operator with a blank)
- `manage.py build_passes`: aggregates passes on a 20-minute gap; also recovers per-pass FROM / TO from `callsign_routes` (VRS) and `aircraft_route_snapshots` (FR24)
- `manage.py healthcheck_alert`: feed watchdog — alerts after over an hour with no update and names DB vs tar1090; when `backup.dir` is set it also checks that backups are not stale; it also alerts when the raw archive falls more than a day behind
- `manage.py refresh_stats_cache`: precomputes the persistent JSON snapshot for `/api/stats` and `/api/discover` and writes it atomically to `data/stats-cache.json` (the previous file survives a failed run)
- `manage.py daily_maintenance`: renames any `*.log` / `*.err` in `data/` over 50 MB to `.1` and compresses it to `.1.gz` on the next run (3 generations each; gunicorn is told to reopen its access / error logs after the rename), then runs the MySQL backup (see "Backup" below), and finally refreshes `callsign_routes` from VRS. `--only rotate` / `--only backup` / `--only vrs` runs just one of them
- `manage.py import_vrs_routes`: sparse-clones / updates [VRS standing-data](https://github.com/vradarserver/standing-data) (CC0) into `data/vrs-standing-data/` and rebuilds `callsign_routes`: it keeps only routes passing within 400 km of the receiver, picks the leg nearest the receiver for multi-leg routes, and names airports as "City (IATA)" (city names follow the old FR24 data). `--backfill-passes` switches old passes to the VRS route where VRS has one (original values are written to `data/route-backfill-*.jsonl.gz` first), `--no-fetch` stays offline, `--dry-run` only counts

Transitional: the management commands are all thin wrappers (`tracking/services/runner.py` → `subprocess.run`) running the old `src/*.py` logic. A second phase will gradually refactor that into `tracking/services/` + `enrichment/services/` as imports.

The old `src/*.py` stays in the working tree as a rollback safety net. After 14 stable days it can be archived into `src/_archived/`.

## Logs / DB

- `data/django-{web,ingest,backfill,healthcheck,stats-cache,maintenance}.{log,err}`: stdout / stderr for each of the 6 launchd jobs
- `data/ingest.log` / `data/browser_bulk_backfill.log`: detailed logs written directly by the old scripts
- Old logs: `*.log.1` (just renamed) and `*.log.1.gz` … `*.log.3.gz` (compressed by `daily_maintenance`, `.1.gz` is the newest)
- `data/.healthcheck_state.json`: the feed watchdog's dedup state (last_alert_at + last_alerted)
- `data/stats-cache.json`: the hourly statistics snapshot behind `/api/stats` + `/api/discover` (written by `refresh_stats_cache`, read-only for web requests)
- MySQL: `127.0.0.1:3308` (`plane-history-mysql-1` from `compose.yaml`, data in the Docker volume `plane-history_mysql-data`), DB `plane_history` (connection info in `src/config.json`)

## Backup

Every day at 04:30, `daily_maintenance` backs up the `plane_history` DB with `docker exec … mysqldump --single-transaction` (except `sightings_raw`: MySQL keeps only 30 days of it, and long-term raw lives in `data/raw-archive/`), gzips it into `backup.dir`, and copies any `data/raw-archive/` day files the backup does not have yet into `backup.dir/raw-archive/`. The newest 14 DB backups are kept (`backup.keep`); archived raw days are never deleted.

- To enable: create a directory on an external disk / NAS and put it in `src/config.json` → `backup.dir`; `backup.container` is the name of the MySQL Docker container (`plane-history-mysql-1` with the repo's `compose.yaml`). An empty `dir` means disabled, and `daily_maintenance` only prints `backup_skipped`
- A missing directory is a failure and is **never created automatically**, so an unmounted disk can't silently send backups to the system disk
- The password reaches the container through the `MYSQL_PWD` environment variable, never through the argv that `ps` shows; backup files are mode 0600 (they hold `auth_user` password hashes and sessions)
- The dump goes to a temporary file first and only takes its final name after the mysqldump `Dump completed` trailer and the gzip CRC check out, so no half-written backup is left behind
- `healthcheck_alert`: when `backup.dir` is set, it pushes if the directory is missing, there is no backup yet, or the newest one is over 36 hours old (24-hour dedup)
- Manual backup: `.venv/bin/python manage.py daily_maintenance --only backup`
- Restore: `launchctl bootout` the ingest / backfill jobs first, then run the following (it drops and recreates the tables in the backup; `sightings_raw` is untouched):

```bash
read -rs MYSQL_PWD && export MYSQL_PWD
gunzip -c <backup.dir>/plane_history-YYYYMMDDTHHMMSSZ.sql.gz \
  | docker exec -i -e MYSQL_PWD <container> mysql -u plane_history plane_history
```

## Web UI

`web.plist` starts gunicorn on `:8765` (`0.0.0.0` bind, reachable on LAN). Open `http://127.0.0.1:8765/` or on LAN `http://192.168.x.x:8765/`.

Pages: `/` (home), `/details` (search / filter / sort), `/stats` (stats + long-window discovery), `/map` (live map), `/aircraft/<hex>/` (single-aircraft history), `/about` (about / system health), `/admin/` (Django admin, read-only tracking / editable registry cache). Three-language switch (Traditional Chinese / Japanese / English).

JSON API:
- `/api/stats`: hourly statistics snapshot (7-day / 24h histogram, heatmap, top 10, records, calendar, compass, speed distribution, peak alt, busiest hour)
- `/api/discover`: discovery curve, rare finds, altitude distribution and all-DB top 10 ICAO from the same hourly snapshot (the `/stats` page fetches this alongside `/api/stats`)
- Both **only read** `data/stats-cache.json` — no slow SQL inside a request. If the snapshot is missing or its version doesn't match, they return 503 `stats_cache_unavailable`; on success they carry an `X-Stats-Cache-Generated-At` header (the frontend uses it to show the snapshot time)
- `/api/live`: tar1090 live aircraft (for the map, with registry enrichment, 1-second TTL cache)
- `/api/aircraft?icao=`: single-aircraft history (registry + passes aggregate, incl. per-pass FROM / TO)
- `/api/aircraft/track?icao=&from=&to=`: a single pass's sightings_raw track (for the alt + gs profile chart)
- `/api/today?day=&sort=&country=&operator=&type=&cat=&from=&to=`: for the home + details pages — rows + filter dropdown options (`cat` = ADS-B emitter-category group)
- `/api/summary?day=`: home-page operator breakdown + total aircraft count
- `/api/about`: receiver / feed status
- `/api/me`: current user info (used by the nav to show login / account)
- `/api/health`: health check (200 / 503)

## Notes

- `samples` = the number of rows the same ICAO produced in `sightings_raw` today
- `passes` = pass count after aggregating on a 20-minute gap
- Routes: `aircraft_passes.from_airport / to_airport` hold the route of each flight. `build_passes` first looks the callsign up in `callsign_routes` (VRS standing-data, refreshed daily by `daily_maintenance`) and only then falls back to `aircraft_route_snapshots`: `browser_bulk_backfill` records a `(icao, flight, from, to, observed_at)` from the FR24 from/to only when that aircraft's callsign was still being received within the last 10 minutes (older snapshots had no such check, and about 40% paired the route with the wrong callsign). `build_passes` only recomputes the last 3 days, so VRS updates never touch old passes. The origin / destination on `/details` and `/stats` use these per-flight routes (the last flight of the day when there are several), falling back to the registry (the route FR24 last showed for the airframe)
- Raw retention: `sightings_raw` keeps only 30 days (`src/prune_raw.py`, the pipeline's last step) while `aircraft_passes` is kept forever. So map tracks / profile charts reach back 30 days, but `/details` and the stats still cover older days (days past the retention floor are rebuilt from passes). The floor comes from `MIN(sightings_raw.seen_at)`, so an empty raw table (nothing ingested yet / just purged) means no floor and therefore no fallback
- Raw archive: `src/archive_raw.py` writes each finished UTC day of raw rows to `data/raw-archive/sightings-YYYY-MM-DD.jsonl.gz` (one row per line, `raw_json` as an object, about 1 MB a day), kept forever for offline analysis. `prune_raw.py` never deletes a day that has not been archived, so a broken archive only lets raw rows pile up in MySQL; `python3 src/healthcheck.py` shows how many days are waiting
- `/api/live` uses a module-level dict cache (process-local, cleared on restart, no Redis needed)
- `/api/stats` + `/api/discover` use a file-backed snapshot (`data/stats-cache.json`): gunicorn checks the mtime before reloading it, and writes go through `os.replace()`, so a half-written JSON is never read
- REG bulk backfill depends on Python `playwright` + `chromium` (installed inside the venv)
- The frontend Three.js + Leaflet are self-hosted in `static/vendor/` (`base.html` import map points `three` at the vendor copy; Leaflet via `{% static %}`), so auth pages load zero third-party executable JS, and the vendored LICENSE files travel with them (THREE MIT / Leaflet BSD-2). The radar background is now the `base.html` default `radar_bg`, so login / back-office pages have it too. Map tiles (Esri World Dark Gray) + the planespotters photo stay external (images, non-executable)
- `push.connie.hk` uses HMAC-header auth; the Python notifier uses `openssl + curl` to stay compatible with the existing shell signing flow
- The feed watchdog dedups 6 hours between alerts to avoid spamming; on recovery (feed back) it sends one `✓ recovered` confirm
- `/coverage` and `/api/coverage` were cut (unclear value); the old URLs 301-redirect to `/`
- i18n: `/about/` uses gettext + `.po`, other pages still use the STRINGS dict in `web/_legacy_strings.py` (transitional); the cookie keeps both `django_language` and the legacy `lang`
