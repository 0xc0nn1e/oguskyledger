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
- Auto-fills `registration / country / aircraft_type`: aircraft that VRS standing-data knows are filled at once, the rest are looked up on the receiver's page every 3 minutes
- `operator` is filled via two paths
  - first inferred from the flight prefix (e.g. `HKE`)
  - then the first three letters of the callsign are looked up in `callsign_operators` (built from this site's own history + VRS standing-data, refreshed daily). FR24 lookups stopped working in 2026-05 and are off by default (`fr24.enabled`)
- When ingest was down (DB unreachable, the machine not logged in…), the missing minutes are refilled from the ~8 hours of snapshots the receiver itself keeps (`gap_fill.mode`, off by default)
- The receiver's own position history (readsb `globe_history` heatmap files, one position every 15 seconds) is copied unchanged into `data/globe_history/` every night (`globe_history.enabled`, off by default), so the receiver machine no longer holds the only copy
- Web dashboard (SKYLEDGER radar theme), multiple pages:
  - `/`: home — recent contacts + today's operator groups + 4 stat tiles (PEAK ALT links into that highest-altitude aircraft)
  - `/details`: historical aircraft-contact search / filter (operator · type · **category (CAT)** · route · country · altitude) + sort. CAT groups the ADS-B emitter category (planes / helicopters / gliders / balloons / parachutes / ultralights / drones / space vehicles / ground vehicles / obstacles / unclassified). Days older than the oldest raw row still on disk (normally anything outside the 30-day retention window) are rebuilt from `aircraft_passes` automatically, so old days stay searchable — except when `sightings_raw` is empty, where there is no floor to compare against and the fallback doesn't kick in
  - `/stats`: 7-day daily flights, last-24h hourly histogram, **last-30-day weekday × hour heatmap**, TOP 10 (type / operator / from / to / **ICAO**, 7-day + all-DB), peak altitude, busiest hour; **all-time records** (fastest, longest-lingering pass, busiest single day), **year-long calendar heatmap** (daily pass count, ~53 weeks), **heading compass** (last-7-day tracks bucketed into 16 points), **reception range chart** (the farthest distance received in each of 16 bearings; switch between the last 30 days and all time, the latter computed from the receiver history mirror), **fastest TOP 10**, **ground-speed distribution histogram**; **long-window section**: cumulative unique-ICAO discovery curve, peak-altitude distribution histogram, rare-finds list (ICAOs seen only 1–2 times). The snapshot time is shown at the top of the page. Daily / hourly charts only cover **complete periods** (the histogram counts back 7 days from yesterday; the 24h chart shows 24 complete hours) so a partial period doesn't look like a crash to zero. The old `/discover` URL 301-redirects here
  - `/map`: live map, tar1090 live positions, FR24-style smooth movement, click for a detailed popup (`/api/live` has a 1-second TTL cache so N clients share one fetch)
  - `/aircraft/<hex>/`: single-aircraft history (aggregate stats, daily appearances, **SVG speed·altitude dual-axis profile chart**, a route map with ▶ replay for each pass, pass log with per-pass FROM / TO + **speed range**, planespotters photo, enrichment data-freshness badge) — click an aircraft from `/`, `/details`, `/map`. The old `/aircraft?icao=` URL auto-redirects
  - `/about`: receiver status + uptime + records today + feed health
  - `/api/health`: monitoring endpoint (200 if DB ok, 503 if dead)
- Category emoji sprinkled before the ICAO: 🚁 helicopter (A7), 🪁 glider (B1), 🎈 balloon / UAV (B2/B6), 🚗 ground vehicle (C\*); airliners left blank to avoid noise
- Three-language i18n (Traditional Chinese / Japanese / English): Django gettext + .po + JavaScriptCatalog (`/about/` fully swapped, other pages still on the legacy STRINGS dict during the transition)
- Django built-in auth + custom login template (`/accounts/login/`; old `/login` 301-redirects)
- Sign-in can go through Ignite (a self-hosted OpenID Connect sign-in service) instead: once `ignite` in `src/config.json` is filled in, the login page is a single "Sign in with Ignite" button, the password and two-factor code are entered at Ignite, and this site no longer checks local passwords (`/admin/` included); only accounts with an allowed role (default `admin`) get in. See the `ignite` setting below
- Login protection (local password sign-in; with Ignite, guessing is stopped at Ignite): 10 wrong passwords from one IP within 15 minutes, or 20 for one username within an hour, lock that IP / username until the window ends (`manage.py unlock_login` clears it at once); http arriving through the reverse proxy can be 301-redirected to https, cookies issued over https get `Secure`, and HSTS can be switched on (`src/config.json` → `django`)
- Privacy: visitors who are not logged in get a coverage map drawn around a rounded centre (a 0.05° grid, not the receiver's real position); `/api/aircraft/track` returns at most 12 hours per request and is rate-limited per visitor IP when not logged in
- Any aircraft the receiver can pick up is treated as "received at home"
- Push rules (`/push-rules/`, editable after login): match by callsign / icao / registration / type / route / country prefix; a push fires when a match is enriched (once per aircraft per day, deduped); if the registration still cannot be found after about 3 minutes the push goes out with the hex instead, and a failed push is retried after roughly 1, 2, 5 and 10 minutes, then every 30 minutes (at most 8 attempts per aircraft per day). Default is HKE / Hong Kong Express (`HKE confirm: <flight no> | <reg> | <from>>HKG`)
- **Helicopter-cluster incident alert**: when several helicopters cluster in a small area (usually meaning a nearby incident/disaster — news + police/fire helicopters gather) → a live warning banner + range circle + member highlight on `/map`, plus a push (you get it even without the map open). Thresholds (count / radius / cooldown) are tunable at `/admin/web/siteconfig/`, with `push_log`-based cooldown dedup; on/off lives in the `/push-rules/` "System alerts" section
- **Emergency-squawk push**: when an aircraft shows 7500 / 7600 / 7700 in two consecutive rounds (about a minute), a push goes out even without the map open (the map still marks it as before). One push per aircraft and code every 6 hours; on/off is also in the `/push-rules/` "System alerts" section
- **"First seen" push**: the first time a type, an airline code (first three letters of the callsign) or an airframe is received, one push per aircraft goes out, e.g. "★ 第一次見（新航空公司、新註冊號）· PEX32G | VQ-BXG | FA8X | Pelican Express | 百慕達". Each of the three has its own switch (`/push-rules/` "System alerts"): new type and new airline are on by default, new registration is off by default because several arrive every day. Records live in the `first_seen` table (history is loaded with `manage.py seed_first_seen`); a mistyped callsign (the airframe already belongs to another operator) does not count as a new airline
- **Daily rare-visitor ranking**: the home page has a "today's rare visitors" list (`/api/rare`, any of the last 14 days). Rarity is scored from how many earlier days the airframe, its type, its airline and its registry country were seen — the fewer, the higher; a new type or a new airline always tops the list. Precomputed hourly by `refresh_stats_cache` (`tracking/services/rare_ranking.py`); web requests only read `data/rare-ranking.json`
- **Year in review**: `/year/<year>/` (`/year/` redirects to the latest year) sums up a whole year on one page: totals of flights, unique aircraft, types, operators and registry countries; the busiest day, the day with most aircraft, the highest, fastest and longest pass and the farthest distance; flights by month, a full-year calendar, the most seen and the rarest aircraft / types / operators, top 10 routes and registry countries, flights by hour, and US military aircraft. Precomputed daily by `daily_maintenance` (`tracking/services/year_review.py`); web requests only read `data/year-review/<year>.json`. The farthest distance comes from the positions in `data/raw-archive/` and in the receiver history mirror (`data/globe_history/`, when present) and, like the public coverage map, is measured only from the position rounded to a 0.05° grid; it is published as whole kilometres, with no bearing and no coordinates
- **Feed watchdog**: checks `MAX(sightings_raw.seen_at)` every 15 minutes; if there's no update for over an hour, pushes an alert naming which of DB / tar1090 went down; the same job also watches passes falling behind, backups, the raw archive, the stats cache, disk space, the backfill job, site 500s / login lockouts and the gap-fill self-check (see `healthcheck_alert` below). A machine that is down cannot report itself, so `scripts/external_watchdog.py` can run on a second machine and poll `/api/health` (see "External watchdog" below)
- **Reception health**: a panel at the top of `/stats` shows how many of the regulars that should have passed in the last couple of hours were actually seen, with a 24-hour trend. Regulars are callsigns seen on 10 or more of the last 14 reference days ("bad days" with over 3 hours of degraded reception or outage are skipped, so the baseline does not shrink along with a fault). When the share drops below 60% and the last 60 minutes of traffic is also under 80% of normal, for 45 minutes in a row, reception counts as degraded — the case the feed watchdog cannot see, where rows keep arriving but the far aircraft quietly disappear (antenna, feed line, receiver software). Plain statistics, computed every 5 minutes by a separate forecast job (`forecast/`, no Django import); the web only reads `data/ml/health.json`. No push by default: turn on `forecast.reception_alert` for that (quiet from 00:00 to 07:00 JST; when the feed is down altogether the feed watchdog reports it, not both)
- **Coming up** (logged-in only): under the reception health panel on `/stats`, a list of the flights that match an enabled callsign push rule, from 3 hours ago to 20 hours ahead: when each is expected to pass (± a range), whether it has passed (and how early or late), or whether the range has gone by without it being seen. When the expected range falls in a reception outage the row says so instead of calling the flight late. The expected time is the median of the times the same callsign passed over the last 28 days within the same schedule season, and the range is ± max(8 minutes, 2.75 × MAD), which holds about 8 in 10 of the flights that do show up; flights seen on fewer than 70% of the last 14 days are left out. For flights the same aircraft flies back and forth, once the previous leg (the same callsign on at least 60% of the last 28 days) has passed, the expected time moves with how early or late it was (by 0.6 of it). Plain statistics, using only what this receiver has seen itself; forecast versus actual is logged every day and the panel shows the accuracy over the last 28 days, overall and per flight. A list only for now: no advance push
- **Hourly traffic forecast**: a panel under the 24-hour histogram on `/stats` overlays today's actual passes per hour (bars) on the forecast (stepped line) and its range (shaded band); a switch in the panel header shows tomorrow. The forecast is the median of the same hour on the last 4 days of the same weekday (Japanese public holidays count as Sunday; holidays come from the `holidays` package by year, nothing is hard-coded), looking back at most 6 weeks and skipping "bad days" and outage hours. The range runs from the lowest to the highest of those days, widened by 10%. Gradient boosting was tried offline and was only about one pass per hour better, so only the statistical version ships. The forecast job logs forecast versus actual every day (`data/ml/traffic-log.jsonl`), and the panel states the average error per hour over the last 28 days and the share of hours that fell inside the range
- **Winds aloft**: a panel on `/stats` builds wind speed and direction by altitude from the wind that aircraft report themselves (`ws` / `wd` as decoded by the receiver): one layer per 2,000 ft, a bar for the speed and an arrow pointing where the wind blows to, with the strongest layer above 20,000 ft marked as the jet stream; next to it, the daily jet stream strength over the last 28 days. These are observations, not a forecast: each layer takes the median of the east–west and north–south components and needs at least 20 observations from 5 aircraft, and aircraft in a turn are left out; the window is the last 6 hours by day and widens by itself to 12 or 24 hours at night when traffic is thin. Compared offline with radiosonde soundings the error was about 13 kt
- **Destination estimate for flights without a route** (shadow: shown only when logged in until `forecast.dest.publish` is turned on): for passes that have a flight callsign but no route, the pass history on the aircraft page shows an estimated destination **region** in the destination column as "≈ region" in italics (for example "≈ North America"), and a panel on `/stats` lists how many flights were estimated per region over the last 28 days together with the results of the self-checks. Only the region is estimated, never the airport; an estimate is never written to the DB or shown as a real route. Two sources, both plain statistics: (1) VRS does have a route for the callsign, but the route passes farther from the receiver than the import limit (400 km) — it is used when the route is within 2,000 km and the direction flown on this pass agrees with it (towards the destination and away from the origin, each within 60°); (2) for callsigns VRS does not know, a lookup table built from flights that do have a route (heading × bearing where the aircraft left the coverage area × climbing / level / descending × altitude band): a cell needs at least 30 samples with 95% of them going to one region, and a region is only used when a hold-out check (whole airlines left out) gets it right at least 90% of the time. A source that fails its self-check stops estimating by itself. Only finished passes are estimated (20 minutes after the aircraft was last seen; a half-flown track gives wrong answers) and the estimates are rebuilt once an hour, so one appears roughly 20–80 minutes after a pass ends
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

The remaining settings have defaults in `src/config.example.json`; change them only when needed:

- `django.trusted_proxies` + `django.client_ip_header`: the reverse proxy's IP and the header in which it forwards the visitor's IP (`CF-Connecting-IP` for Cloudflare). The login limit and the API rate limit use them to tell visitors apart; when unset, `REMOTE_ADDR` is always used
- `django.secure_proxy_header`: which header and value mean "the visitor is on https" (default `X-Forwarded-Proto: https`)
- `django.https_redirect` / `django.hsts_seconds`: redirect proxied http to https, and the HSTS max-age. Off by default; a wrong header setting sends everyone into a redirect loop, so check the headers in the access log before switching it on
- `ignite` (all empty by default = local password sign-in): sign-in through Ignite turns on once all four of `issuer` (Ignite's URL), `client_id`, `client_secret` and `redirect_uri` (`https://your-domain.example.com/auth/callback`, exactly as registered at Ignite) are set. `allowed_roles` (default `["admin"]`) lists the Ignite roles that may sign in: anyone signed in here is effectively the owner (sees the receiver's coordinates, can edit push rules), so think twice before adding `user`. Register the client at Ignite with `ignite create-client --name your-domain.example.com --redirect-uri https://your-domain.example.com/auth/callback --scope role --allowed-role admin`; the `client_secret` is shown only once. Restart web after changing these; `manage.py check` reports a half-filled block or a `redirect_uri` that does not match. The first sign-in through Ignite creates a Django user with no password (identified by `sub`, username `ignite-<sub>`; the `admin` role is staff + superuser). Signing out ends only this site's session. Sign-in works only at the registered address (opened by LAN IP, the page points back to it). Clear the four values and restart to return to local password sign-in (the local accounts stay in the DB)
- `fr24.enabled`: turn FR24 lookups back on (off by default)
- `gap_fill.mode`: `off` (default) / `dry-run` (only reports what it would fill, no DB writes) / `fill`
- `globe_history`: the local mirror of the receiver's heatmap history. Nothing is copied until `enabled` (default `false`) is on; an empty `base_url` is derived from `source.aircraft_json_url` (`…/globe_history/`); `start_date` is how far back to backfill; `rate_per_sec` (default 3, hard cap 5) and `max_requests` (default 3000 per night, 0 = unlimited) throttle requests to the receiver; with `alert` on, two nights without a new file send a push; `track_source` picks where `/aircraft/<icao>/` gets its track from (`auto`, the default: the mirror's 15-second positions whenever the mirror is complete for that pass; `fallback`: only once raw has been pruned; `off`: never); `public` (default `false`) opens the mirrored tracks to visitors who are not logged in
- `forecast.enabled` (default `false`): turn on once the forecast job is installed, so `healthcheck_alert` watches whether the job has stopped (pushes when `data/ml/health.json` has not been updated for over an hour). `forecast.reception_alert` (default `false`): when on, a change to degraded reception pushes an alert and the recovery is reported once; when off the job runs in shadow mode — it still computes and records (`would_alert` in `data/ml/health-YYYY-MM.jsonl`) but nothing is pushed. `forecast.dest.publish` (default `false`): whether the destination estimates are public. When off they run in shadow: the job still computes them and they are shown only when logged in (the `/stats` panel and the "≈" on the aircraft page); when on, every visitor sees them. Restart web after changing it
- `backup.external_marker` / `backup.external_max_age_hours`: a backup made outside this machine (see "Backup" below)
- `backup.drill_max_age_days` (default 100, 0 = never remind) / `backup.drill_image` (default `mysql:8.4`): how long a backup may go without a restore drill before a reminder goes out, and which MySQL image the drill uses (see "Backup" below)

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
.venv/bin/python manage.py createsuperuser   # not needed when signing in through Ignite (see the `ignite` setting)

# 3. try a pipeline run
.venv/bin/python manage.py ingest_pipeline
.venv/bin/python manage.py browser_bulk_backfill
.venv/bin/python manage.py healthcheck_alert
.venv/bin/python manage.py refresh_stats_cache
```

## Auto-run (launchd · 6 plists, plus the optional forecast job)

```bash
cp com.connie.plane-history.{web,ingest,backfill,healthcheck,stats-cache,maintenance}.plist ~/Library/LaunchAgents/
for L in web ingest backfill healthcheck stats-cache maintenance; do
  launchctl bootstrap gui/$(id -u) ~/Library/LaunchAgents/com.connie.plane-history.$L.plist
done
```

| Plist | What | Schedule |
|---|---|---|
| `.web` | gunicorn `:8765` (`0.0.0.0` bind, reachable on LAN; configured in `gunicorn.conf.py`: 2 gthread workers × 4 threads) | KeepAlive |
| `.ingest` | `manage.py ingest_pipeline`, 8-step sequential | StartInterval=60 |
| `.backfill` | `manage.py browser_bulk_backfill` | StartInterval=180 |
| `.healthcheck` | `manage.py healthcheck_alert` | StartInterval=900 |
| `.stats-cache` | precomputes persistent `/api/stats` + `/api/discover` snapshots and the daily rare-visitor ranking (`/api/rare`) | StartInterval=3600 |
| `.maintenance` | `manage.py daily_maintenance`: log rotation + MySQL backup + VRS route / airline-name update + receiver history mirror + year in review | daily 04:30 |
| `.forecast` (optional) | `.venv-analysis/bin/python -m forecast tick`: reception health, pass forecast, hourly traffic forecast, winds aloft, destination estimates (no Django, read-only DB connection) | StartInterval=300 |

`.forecast` runs in the offline-analysis venv (`uv venv .venv-analysis && uv pip install -p .venv-analysis -r analysis/requirements.txt`), leaving the production `.venv` alone. Its plist is written like the other interval jobs: `ProgramArguments` are `.venv-analysis/bin/python`, `-m`, `forecast`, `tick`; `StartInterval` 300; stdout / stderr go to `data/forecast.log` / `data/forecast.err`. Once it is installed, set `forecast.enabled` to `true`.

The sequence inside `ingest_pipeline`:

1. `manage.py ingest` (subprocess-wraps `src/ingest.py --once`)
2. `src/gap_fill.py` (fault-tolerant, continues on non-zero rc): finds the minutes without a successful round in `data/django-ingest.log` and refills them from the receiver's snapshot history (`gap_fill.mode`, off by default). Refilled rows carry `"gap_fill": true` in `raw_json` and never trigger a push; once a day it compares itself field by field against normally ingested rows and writes nothing if they disagree
3. `manage.py enrich_registry`
4. `manage.py backfill_reg_browser` (fault-tolerant, continues on non-zero rc)
5. `manage.py enrich_operator`
6. `manage.py build_passes`
7. `src/archive_raw.py` (fault-tolerant, continues on non-zero rc): archives each finished UTC day of `sightings_raw` to `data/raw-archive/sightings-YYYY-MM-DD.jsonl.gz` (at most 3 days per run)
8. `src/prune_raw.py` (fault-tolerant, continues on non-zero rc): drops `sightings_raw` older than 30 days, but never a day that has not been archived

After the 8 steps it also runs three live alerts, all independent of the steps above: the emergency-squawk push (it looks at the raw rows just written, `tracking/services/squawk_alert.py`), the "first seen" push (`tracking/services/first_seen.py`) and the helicopter-cluster alert (`query_live` snapshot → detect → cooldown dedup → push).

`browser_bulk_backfill.py` fills:
- `registration`
- `country`
- `aircraft_type` (e.g. `A21N`, `B77W`)
- `operator` (needs `fr24.enabled`, off by default)

Rules:
- `registration / country / aircraft_type` come from the receiver's page. Aircraft that never resolve are retried less and less often: the first two lookups run on consecutive rounds, the third 30 minutes later, then one every 6 hours (`data/.reg-lookup-attempts.json`)
- `operator` can only come from FR24; with FR24 off by default, airline names now come from `enrich_operator`
- country is always stored in Chinese: the table lives in `src/country_names.py` (206 countries / territories), an existing Chinese name is never overwritten, and the registration prefix separates territories such as Hong Kong, Macau and the Cayman Islands

## Key management commands

- `manage.py ingest`: fetches tar1090 `aircraft.json` into `sightings_raw`, and pushes to `push.connie.hk` when a callsign matches a broadcast rule (HKE/UO) and the registry already has the enriched registration. Checks before writing (`src/feed_filters.py`): if the `now` in `aircraft.json` is more than 120 seconds off the local clock (a frozen receiver JSON), nothing is written that round and it exits 1; aircraft with no message for over 60 seconds are skipped; altitude and speed outside a plausible range (speed > 800 kt) are stored as NULL, while `raw_json` keeps the original values
- `manage.py ingest_pipeline`: the 8-step sequence (listed above) + the emergency-squawk / first-seen / helicopter-cluster pushes
- `manage.py enrich_registry`: adds new aircraft to the registry; when VRS standing-data has the airframe its registration / type are filled at once, otherwise the country is guessed from the ICAO prefix
- `manage.py backfill_reg_browser`: browser-based REG backfill (quick source)
- `manage.py browser_bulk_backfill`: Playwright bulk backfill — sweeps ICAOs missing `registration / country / aircraft_type / operator` and writes them back; after filling, if it's HKE / Hong Kong Express and the callsign was broadcast, sends an `HKE confirm` push (once a day). A failing script exits non-zero (visible as the launchd last exit code)
- `manage.py enrich_operator`: fills operator / operator_country by flight prefix, falling back to `callsign_operators`; never overwrites an operator that is already there
- `manage.py build_passes`: aggregates passes on a 20-minute gap; also recovers per-pass FROM / TO from `callsign_routes` (VRS) and `aircraft_route_snapshots` (FR24)
- `manage.py healthcheck_alert`: feed watchdog — alerts after over an hour with no update and names DB vs tar1090. It also watches, each with its own dedup: passes more than an hour behind raw, piled-up chromium processes, gunicorn worker timeouts, stale backups (`backup.dir` / `backup.external_marker`; a weekly reminder when neither is set), a backup that has gone too long without a restore drill (`backup.drill_max_age_days`, weekly reminder), the raw archive more than a day behind, a stats cache older than 3 hours, disk space (the machine and inside the MySQL container), the backfill job not finishing a round in 30 minutes, new 500s or login lockouts in `data/django-app.log`, repeated gap-fill self-check failures, and the receiver history mirror going two nights without a new file (`globe_history.alert`, off by default), the forecast job having stopped (`forecast.enabled`), and reception turning degraded and recovering (`forecast.reception_alert`, off by default)
- `manage.py refresh_stats_cache`: precomputes the persistent JSON snapshot for `/api/stats` and `/api/discover` and writes it atomically to `data/stats-cache.json` (the previous file survives a failed run), then computes the rare-visitor ranking for the last 14 days into `data/rare-ranking.json`. The two are independent — one failing does not block the other; `--only stats` / `--only rare` runs just one
- `manage.py daily_maintenance`: renames any `*.log` / `*.err` in `data/` over 50 MB to `.1` and compresses it to `.1.gz` on the next run (3 generations each; gunicorn is told to reopen its access / error logs after the rename), then runs the MySQL backup (see "Backup" below), then refreshes `callsign_routes` and `callsign_operators` from VRS, then copies the receiver's heatmap history (`sync_globe_history`), and finally recomputes the year in review. `--only rotate` / `--only backup` / `--only vrs` / `--only globe` / `--only year` runs just one of them
- `manage.py sync_globe_history`: copies the receiver's `globe_history/YYYY/MM/DD/heatmap/NN.bin.ttf` (one file per UTC half hour) into `data/globe_history/`. It works newest first, validates every file (gzip, record length, timestamps inside that half hour) before it is stored, and never overwrites a stored file; it can be interrupted and resumed at any time, and slots the receiver does not have are remembered in `mirror-state.json` and not asked for again. With `globe_history.enabled` off it only prints `globe_history_skipped` (`--force` runs anyway). `--max-requests 0` backfills everything in one go (about 12,800 requests, roughly 70 minutes at 3 per second; a run stops after 30 minutes and the next one continues); `--probe` checks read-only that the receiver's files look as expected; `--verify-db` compares one mirrored slot with `sightings_raw`; `--retry-bad` retries slots that failed validation. After a run, days that have become complete (all 48 slots settled) are added to the all-time coverage data in `data/coverage-history.json`; `--no-sync` does only that step and touches no network. The format is described in `tracking/services/globe_heatmap.py`
- `manage.py refresh_year_review`: computes the year in review into `data/year-review/<year>.json` (from the first year with data to the current one; the current year runs through yesterday). Once a year is over it is frozen from 8 January of the next year and no longer recomputed daily; pass `--force` to recompute it after backfilling old data. `--year 2026` computes a single year
- `.venv-analysis/bin/python -m forecast tick`: one run of the forecast job (launchd runs it every 5 minutes): computes reception health, the hourly traffic forecast and the pass forecast (which also reads `push_rules` and `callsign_routes`) from `aircraft_passes` and winds aloft from `sightings_raw`, once an hour estimates the destination region of flights without a route (reads `callsign_routes`, the last 28 days of positions in `sightings_raw`, `data/vrs-standing-data/` and the receiver position in `config.json`; skipped by itself when the position is not set or the VRS data is missing), and writes `data/ml/`. The DB connection is set read-only; the first run replays the last 60 days by itself to mark the "bad days", and after the job has been off for a few days it catches up in one go. `--now 2026-12-23T12:00` (pretend it is that time, for trying old data), `--out <dir>` (write elsewhere), `--only health,traffic` (run just these)
- `.venv-analysis/bin/python -m forecast backtest --from YYYY-MM-DD --to YYYY-MM-DD`: replays the health rule over past passes and prints how often it would have alerted, which days were bad, and a comparison with the old rule (60 minutes without a pass). Read-only, writes nothing; `--step 15` changes the tick interval (default 5 minutes)
- `.venv-analysis/bin/python -m forecast status`: prints a summary of the current `health.json`
- `manage.py import_vrs_routes`: sparse-clones / updates [VRS standing-data](https://github.com/vradarserver/standing-data) (CC0) into `data/vrs-standing-data/` and rebuilds `callsign_routes`: it keeps only routes passing within 400 km of the receiver, picks the leg nearest the receiver for multi-leg routes, and names airports as "City (IATA)" (city names follow the old FR24 data). The same run rebuilds `callsign_operators` (callsign designator → airline name; the naming rules are in `src/vrs_lookup.py`). `--backfill-passes` switches old passes to the VRS route where VRS has one (original values are written to `data/route-backfill-*.jsonl.gz` first), `--backfill-operators` fills old passes that have no airline name (original values go to `data/operator-backfill-*.jsonl.gz`), `--no-fetch` stays offline, `--dry-run` only counts
- `manage.py normalise_countries`: rewrites the country names in `aircraft_registry_cache` and `aircraft_passes` to Chinese (table: `src/country_names.py`). Preview by default, `--apply` writes; the original values are written to `data/country-fix-*.jsonl.gz` first. Aircraft without a registration are never assigned a country from their ICAO block (they are mostly noise or mis-set transponders)
- `manage.py seed_first_seen`: builds the `first_seen` table from `aircraft_passes` and the registry (the first sighting of every airframe, type and airline code; the "first seen" push uses it to know what is new). Preview only by default, `--apply` writes; safe to re-run, it only adds what is missing
- `manage.py restore_raw_archive`: reads the day files in `data/raw-archive/` back into `sightings_raw` (for use after restoring the DB from a backup, see "Backup" below). It only fills days that have no rows at all in MySQL, and by default only days inside the 30-day retention window; it previews unless `--apply` is given. `--from` / `--to` pick UTC days, `--new-ids` lets MySQL assign new ids (only needed when the archived ids collide with existing rows), `--include-expired` also writes days past retention (the pipeline's next prune removes them again; for ad-hoc analysis)
- `manage.py restore_drill`: the restore drill (see "Backup" below): restores a backup into a throwaway MySQL container and checks it, without touching the live DB; `--dump` / `--tail` name the backup files, `--raw-days` sets how many of the newest archived raw days to check. The result goes to `data/restore-drill.json`
- `manage.py unlock_login`: clears the failed-login counters, unlocking at once (local password sign-in only)

Transitional: the management commands are all thin wrappers (`tracking/services/runner.py` → `subprocess.run`) running the old `src/*.py` logic. A second phase will gradually refactor that into `tracking/services/` + `enrichment/services/` as imports.

The old `src/*.py` stays in the working tree as a rollback safety net. After 14 stable days it can be archived into `src/_archived/`.

## Logs / DB

- `data/django-{web,ingest,backfill,healthcheck,stats-cache,maintenance}.{log,err}`: stdout / stderr for each of the 6 launchd jobs
- `data/forecast.log` / `data/forecast.err`: stdout (one JSON object per line: one per tick, plus `baselines_built`, `day_closed`, `traffic_built`, `winds_daily`, `passes_built`, `dest_built`, `task_failed`) / stderr of the forecast job
- `data/django-access.log` / `data/django-error.log`: gunicorn. Each access-log line ends with the visitor headers forwarded by the proxy (`cf-connecting-ip`, `x-forwarded-for`, `x-forwarded-proto`, `cf-visitor`), the request time (microseconds) and the worker pid
- `data/django-app.log`: Django's own warnings / errors (500 tracebacks, CSRF failures, login lockouts), one JSON object per line
- `data/ingest.log` / `data/browser_bulk_backfill.log`: detailed logs written directly by the old scripts
- Old logs: `*.log.1` (just renamed) and `*.log.1.gz` … `*.log.3.gz` (compressed by `daily_maintenance`, `.1.gz` is the newest)
- `data/.healthcheck_state.json`: the feed watchdog's dedup state (last_alert_at + last_alerted)
- `data/stats-cache.json`: the hourly statistics snapshot behind `/api/stats` + `/api/discover` (written by `refresh_stats_cache`, read-only for web requests)
- `data/rare-ranking.json`: the daily rare-visitor ranking for the last 14 days (written by `refresh_stats_cache`, read-only for `/api/rare`)
- `data/year-review/<year>.json`: the year in review (written by `daily_maintenance`, read-only for `/api/year/<year>`); `range-cache.json` in the same directory is an internal per-day cache of the farthest distance and is never served
- `data/login-throttle/`: failed-login counters (a file cache shared by the gunicorn workers; local password sign-in only)
- `data/.gap-fill-state.json` / `data/.reg-lookup-attempts.json`: state for gap filling and for receiver-page lookups
- `data/restore-drill.json`: the result of the last restore drill (written by `restore_drill`, read by `healthcheck_alert`)
- `data/globe_history/YYYY/MM/DD/heatmap/NN.bin.ttf`: the mirror of the receiver's heatmap history (written by `sync_globe_history`, byte-identical to the receiver's files; about 150 MB a year); `mirror-state.json` in the same directory records the slots the receiver does not have and the result of the last run
- `data/coverage-history.json`: per-day aggregates for the all-time coverage chart (the farthest distance in each bearing per day; written by `sync_globe_history`, read by `refresh_stats_cache`, never served). A single stray position does not count: it needs two consecutive positions of the same aircraft, or a second aircraft, to back it up. Old days keep the `receiver.lat` / `lon` they were computed with: to recompute after changing the coordinates, rename the file and run `manage.py sync_globe_history --no-sync`
- `data/ml/`: output of the forecast job, written only by it. `health.json` (reception health, read by `/api/forecast`), `state.json` (the state machine and the running totals for the day), `baselines.json` (the regulars for yesterday and today plus today's traffic reference, rebuilt on the first tick of each day), `days.jsonl` (one record per finished day: minutes degraded, minutes of outage, whether it was a bad day; append-only), `health-YYYY-MM.jsonl` (one line per tick, including `would_alert`), `traffic.json` (the hourly forecast and range for today and tomorrow, with actual counts for the hours of today that have passed; read by `/api/forecast`), `traffic-base.json` (the forecast itself, rebuilt on the first tick of each day), `traffic-log.jsonl` (one line per day of forecast versus actual; append-only), `winds.json` (wind by altitude and the jet stream right now; read by `/api/forecast`), `winds-daily.jsonl` (one line per day of jet stream strength; append-only), `pass-forecast.json` (the pass forecast for flights matching a push rule, with their current status; read by `/api/forecast`), `pass-base.json` (expected times for every regular for yesterday, today and tomorrow plus the previous-leg table, rebuilt on the first tick of each day), `pass-log.jsonl` (one line per forecast of forecast versus actual, written up to the day before yesterday; append-only; the first run fills in the last 28 days, and a newly added rule is logged from the day it is added), `dest.json` (estimated destination regions for flights without a route over the last 28 days plus the self-check results, rebuilt once an hour; `/api/forecast` reads the summary and `/api/aircraft` the per-pass estimates), `dest-log.jsonl` (one line per estimate: date, pass, callsign, region, source; written up to yesterday, closed one hour after midnight JST so that passes around midnight have finished; append-only; the first run fills in the last 28 days marked `seeded`; when a callsign later gets a route in `callsign_routes` the estimate is scored against it). None of the output contains positions, distances or bearings
- MySQL: `127.0.0.1:3308` (`plane-history-mysql-1` from `compose.yaml`, data in the Docker volume `plane-history_mysql-data`), DB `plane_history` (connection info in `src/config.json`)

## Backup

Every day at 04:30, `daily_maintenance` does three things, each on its own (if one fails the others still run, and the error is reported at the end):

1. Copies any `data/raw-archive/` day files the backup does not have yet into `backup.dir/raw-archive/`. This needs no DB, so it still happens on a day the DB is down; archived raw days in the backup are never deleted
2. Main dump `plane_history-<UTC time>.sql.gz`: the `plane_history` DB via `docker exec … mysqldump --single-transaction`, except `sightings_raw` (MySQL keeps only 30 days of it, and long-term raw lives in `data/raw-archive/`)
3. Raw tail `plane_history-<same time>.raw-tail.sql.gz`: the structure of `sightings_raw` plus the rows of the days not archived yet (normally just today); only made when the main dump succeeded

The three together make a complete restore. The newest 14 main dumps are kept (`backup.keep`), and a raw tail is kept and deleted together with its main dump.

- To enable: create a directory on an external disk / NAS and put it in `src/config.json` → `backup.dir`; `backup.container` is the name of the MySQL Docker container (`plane-history-mysql-1` with the repo's `compose.yaml`). An empty `dir` means disabled, and `daily_maintenance` only prints `backup_skipped`
- A missing directory is a failure and is **never created automatically**, so an unmounted disk can't silently send backups to the system disk
- The password reaches the container through the `MYSQL_PWD` environment variable, never through the argv that `ps` shows; backup files are mode 0600 (they hold `auth_user` password hashes and sessions)
- The dump goes to a temporary file first and only takes its final name after the mysqldump `Dump completed` trailer and the gzip CRC check out, so no half-written backup is left behind
- `healthcheck_alert`: when `backup.dir` is set, it pushes if the directory is missing, there is no backup yet, or the newest one is over 36 hours old (24-hour dedup)
- A backup made outside this machine (e.g. another script pushing to a NAS every day): put the path of the marker file it writes after each successful run in `backup.external_marker`; `healthcheck_alert` pushes when the marker is missing or older than `backup.external_max_age_hours` (default 30). With both `backup.dir` and `backup.external_marker` empty the data exists only on this machine, and a reminder goes out once a week
- Manual backup: `.venv/bin/python manage.py daily_maintenance --only backup`
- Restore drill: `.venv/bin/python manage.py restore_drill`. A backup is only proven by restoring it: this starts a throwaway MySQL container (named `plane-history-restore-drill-<random>`, listening only on a random `127.0.0.1` port, capped at 768 MB / one CPU, image from `backup.drill_image`, never pulled automatically), loads the backup into it, checks that the tables are all there, that the main tables have rows, how old the newest pass is, and that the two newest archived raw days can be written back in, then removes the container. **It never touches the live DB.** With no argument it uses the newest backup in `backup.dir`; if `backup.dir` is not set it makes a dump on the spot (which proves the procedure and the dump format, but not a copy kept elsewhere). For a backup kept on a NAS, fetch one file and run `restore_drill --dump <file>` (any whole-DB mysqldump works; for this project's main dump add `--tail <raw tail>`). The result goes to `data/restore-drill.json`; when a backup is configured but no drill has been done, the last one failed, or the last one is older than `backup.drill_max_age_days` (default 100), `healthcheck_alert` sends a reminder once a week
- Restore: `launchctl bootout` the ingest / backfill jobs first, then run the three steps below in order. The main dump drops and recreates the tables it contains; the raw tail drops and recreates `sightings_raw`, so it must be loaded **before** `restore_raw_archive`; `restore_raw_archive` reads the days inside the 30-day retention window that have no rows at all in MySQL back from `data/raw-archive/` (preview by default, `--apply` writes). A brand-new MySQL needs no separate `src/init_db.py` run. If the machine's disk is gone as well, copy `backup.dir/raw-archive/` back to `data/raw-archive/` first

```bash
read -rs MYSQL_PWD && export MYSQL_PWD
for f in plane_history-YYYYMMDDTHHMMSSZ.sql.gz plane_history-YYYYMMDDTHHMMSSZ.raw-tail.sql.gz; do
  gunzip -c "<backup.dir>/$f" | docker exec -i -e MYSQL_PWD <container> mysql -u plane_history plane_history
done
.venv/bin/python manage.py restore_raw_archive --apply
```

## External watchdog

`healthcheck_alert` runs on the same machine as the site: when the machine is down, has rebooted and nobody has logged in yet (launchd jobs only start after login), or has lost its network, it cannot say so. `scripts/external_watchdog.py` is a standalone script (Python 3 standard library only, no need for the repo) to copy to a second machine (a NAS, say) and run every 5 minutes from cron / a task scheduler:

```bash
python3 external_watchdog.py --url mac=http://192.168.x.x:8765/api/health \
    --push-secret-file /path/to/push-secret --state-file /path/to/watchdog-state.json
```

- `--url name=URL` can be given several times (for example one straight to the machine and one through the public address), each tracked on its own; healthy means HTTP 200 with `status` equal to `ok` (the site and the DB are up; a stopped receiver is reported by the machine's own `healthcheck_alert`). The host in the URL must be in `django.allowed_hosts`
- It notifies after 2 unhealthy checks in a row (`--fail-after`), repeats every 6 hours (`--repeat-hours`) and notifies once on recovery; a notification that could not be delivered is retried on the next run
- Two ways to notify, at least one required: `--push-secret-file` (the same HMAC push this project uses, with the secret in a `chmod 600` file) and `--notify-command` (a local command that gets the text as its last argument, such as the NAS's own notification tool). If the push server sits on the same machine or network, a push cannot get out when that machine is down or the whole network is offline, and the second way is what still works
- `--dry-run`: checks and prints but sends nothing and leaves the state file alone; use it to try the setup

## Web UI

`web.plist` starts gunicorn on `:8765` (`0.0.0.0` bind, reachable on LAN; workers / log format are in `gunicorn.conf.py`). Open `http://127.0.0.1:8765/` or on LAN `http://192.168.x.x:8765/`.

Pages: `/` (home), `/details` (search / filter / sort), `/stats` (stats + long-window discovery), `/year/<year>/` (year in review), `/map` (live map), `/aircraft/<hex>/` (single-aircraft history), `/about` (about / system health), `/admin/` (Django admin, read-only tracking / editable registry cache). Three-language switch (Traditional Chinese / Japanese / English).

JSON API:
- `/api/stats`: hourly statistics snapshot (7-day / 24h histogram, heatmap, top 10, records, calendar, compass, speed distribution, peak alt, busiest hour)
- `/api/discover`: discovery curve, rare finds, altitude distribution and all-DB top 10 ICAO from the same hourly snapshot (the `/stats` page fetches this alongside `/api/stats`)
- Both **only read** `data/stats-cache.json` — no slow SQL inside a request. If the snapshot is missing or its version doesn't match, they return 503 `stats_cache_unavailable`; on success they carry an `X-Stats-Cache-Generated-At` header (the frontend uses it to show the snapshot time)
- The coverage maps in `/api/stats` (`coverage` for the last 30 days, `coverage_all` for all time; `coverage_all` is `null` until there is a receiver history mirror) are the public version (centre rounded to a 0.05° grid) for visitors who are not logged in; only a logged-in user gets the ones computed from the receiver's real position
- `/api/rare?day=YYYY-MM-DD`: the rare-visitor ranking for one JST day (top 20, with score, badges and how many earlier days each dimension was seen); it **only reads** `data/rare-ranking.json`. Returns 503 `rare_ranking_unavailable` when the snapshot is missing, 404 `out_of_range` (with `available_from` / `available_to`) for a day before the oldest ranked day or after today, and `pending: true` for a day inside the range that has not been computed yet. On success it carries an `X-Rare-Ranking-Generated-At` header
- `/api/year/<year>`: the year in review for that year; it **only reads** `data/year-review/<year>.json`. Returns 404 `year_review_unavailable` when it has not been computed; on success it carries an `X-Year-Review-Generated-At` header. `final: true` means the year is frozen
- `/api/forecast`: output of the forecast job: `health` (reception health: state, score, regulars expected / seen, traffic ratio, thresholds, 24-hour trend), `traffic` (the hourly forecast and range for today and tomorrow, today's actual counts, accuracy over the last 28 days), `winds` (wind speed, direction and temperature by altitude, the jet stream, daily jet stream strength over the last 28 days) and `passes` (the pass forecast for flights matching a push rule: expected time and range, status, previous-leg adjustment, route, accuracy over the last 28 days), plus `dest` (summary of the destination estimates for flights without a route: how many flights needed one over the last 28 days, how many got one, counts per region and source, the self-check of each source, and the later scoring). It **only reads** the JSON files in `data/ml/`; when the job is not installed, has stopped, or a file is too old (20 minutes for `health` and `passes`, 26 hours for `dest`, 60 minutes for the others) that part is `null` and the matching `/stats` panel hides itself. The list of regulars not seen (`missing`) and the whole of `passes` (it shows which flights the owner follows) are only included when logged in; `dest` also needs a login until `forecast.dest.publish` is on
- `/api/live`: tar1090 live aircraft (for the map, with registry enrichment, 1-second TTL cache)
- `/api/aircraft?icao=`: single-aircraft history (registry + passes aggregate, incl. per-pass FROM / TO). A pass row without a route whose destination region could be estimated gets an extra `dest_est` (`{region, source}`, same in `/api/aircraft/passes`), separate from `to_airport`; needs a login until `forecast.dest.publish` is on
- `/api/aircraft/track?icao=&from=&to=`: a single pass's track (for the alt + gs profile chart, the route map and the replay). Returns `{points, source, step}`: `source` is `raw` (`sightings_raw`, one point a minute, kept for 30 days), `heatmap` (the receiver history mirror, one point every 15 seconds; raw samples without a position are kept) or `none`. Mirrored tracks need a login (unless `globe_history.public` is on). `from` / `to` are required, must carry a time zone and may span at most 12 hours; without a login it is rate-limited per visitor IP (60 per minute, 2000 per day)
- `/api/today?day=&sort=&country=&operator=&type=&cat=&from=&to=`: for the home + details pages — rows + filter dropdown options (`cat` = ADS-B emitter-category group)
- `/api/summary?day=`: home-page operator breakdown + total aircraft count
- `/api/about`: receiver / feed status
- `/api/me`: current user info (used by the nav to show login / account)
- `/api/health`: health check (200 / 503)

## Tests / lint

```bash
.venv/bin/python manage.py test    # all SimpleTestCase, no test database is created
uvx ruff check .                   # rules in ruff.toml
```

GitHub Actions (`.github/workflows/ci.yml`) runs both on every push / PR, using `src/config.example.json` as the config.

## Notes

- `samples` = the number of rows the same ICAO produced in `sightings_raw` today
- `passes` = pass count after aggregating on a 20-minute gap
- Routes: `aircraft_passes.from_airport / to_airport` hold the route of each flight. `build_passes` first looks the callsign up in `callsign_routes` (VRS standing-data, refreshed daily by `daily_maintenance`) and only then falls back to `aircraft_route_snapshots`: `browser_bulk_backfill` records a `(icao, flight, from, to, observed_at)` from the FR24 from/to only when that aircraft's callsign was still being received within the last 10 minutes (older snapshots had no such check, and about 40% paired the route with the wrong callsign). `build_passes` only recomputes the last 3 days, so VRS updates never touch old passes. The origin / destination on `/details` and `/stats` use these per-flight routes (the last flight of the day when there are several), falling back to the registry (the route FR24 last showed for the airframe)
- Raw retention: `sightings_raw` keeps only 30 days (`src/prune_raw.py`, the pipeline's last step) while `aircraft_passes` is kept forever. So map tracks / profile charts reach back 30 days (when logged in, older passes are drawn from the receiver history mirror's 15-second positions instead, see `globe_history`), but `/details` and the stats still cover older days (days past the retention floor are rebuilt from passes). The floor comes from `MIN(sightings_raw.seen_at)`, so an empty raw table (nothing ingested yet / just purged) means no floor and therefore no fallback
- Raw archive: `src/archive_raw.py` writes each finished UTC day of raw rows to `data/raw-archive/sightings-YYYY-MM-DD.jsonl.gz` (one row per line, `raw_json` as an object, about 1 MB a day), kept forever for offline analysis. `prune_raw.py` never deletes a day that has not been archived, so a broken archive only lets raw rows pile up in MySQL; `python3 src/healthcheck.py` shows how many days are waiting
- `/api/live` uses a module-level dict cache (process-local, cleared on restart, no Redis needed)
- `/api/stats` + `/api/discover` use a file-backed snapshot (`data/stats-cache.json`): gunicorn checks the mtime before reloading it, and writes go through `os.replace()`, so a half-written JSON is never read
- REG bulk backfill depends on Python `playwright` + `chromium` (installed inside the venv)
- The frontend Three.js + Leaflet are self-hosted in `static/vendor/` (`base.html` import map points `three` at the vendor copy; Leaflet via `{% static %}`), so auth pages load zero third-party executable JS, and the vendored LICENSE files travel with them (THREE MIT / Leaflet BSD-2). The radar background is now the `base.html` default `radar_bg`, so login / back-office pages have it too. Map tiles (Esri World Dark Gray) + the planespotters photo stay external (images, non-executable)
- `push.connie.hk` uses HMAC-header auth; the Python notifier uses `openssl + curl` to stay compatible with the existing shell signing flow
- The feed watchdog dedups 6 hours between alerts to avoid spamming; on recovery (feed back) it sends one `✓ recovered` confirm
- `/coverage` and `/api/coverage` were cut (unclear value); the old URLs 301-redirect to `/`
- i18n: `/about/` uses gettext + `.po`, other pages still use the STRINGS dict in `web/_legacy_strings.py` (transitional); the cookie keeps both `django_language` and the legacy `lang`
