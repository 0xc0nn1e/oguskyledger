"""緊急 squawk（7500 / 7600 / 7700）→ push。ingest_pipeline 每輪跑完之後行一次。

地圖一向有標記緊急 squawk，但冇開住地圖就唔知。呢度睇返啱啱寫入嘅 sightings_raw：

- 一架機最新嗰行係今輪嘅、係緊急 code，而且之前一輪都係同一個 code，先當真。
  60 秒先抽一次樣，單獨一行可能係解碼錯；真有事嘅機通常會保持個 code 好多分鐘
  （raw 存檔頭 82 日得一次：7600，連續 7 分鐘）。代價係遲一分鐘先通知。
- 同一架機同一個 code，送到之後 COOLDOWN_MINUTES 內唔再送；送唔到隔幾分鐘再試
  （ingest_pipeline.heli_cooling，同直升機群集一樣）。dedup 靠 push_log（label = SQUAWK-<code>），
  唔使新表。
- 補缺口（gap_fill）嘅 row 冇 squawk，所以唔會觸發。

開關：SiteConfig.squawk_alert_enabled（/push-rules/ 「系統提示」）。
"""

import json
from datetime import datetime, timedelta, timezone

from django.db import connection

from src import vrs_routes

# code → push 入面嘅講法
SQUAWKS = {'7500': '劫機', '7600': '通訊失效', '7700': '緊急情況'}
LABEL_PREFIX = 'SQUAWK-'      # push_log.label = SQUAWK-7700，同時係 dedup key

WINDOW_SECONDS = 200          # 睇返幾耐嘅 raw：今輪連之前兩輪，pipeline 遲少少都包到
FRESH_SECONDS = 75            # 最新嗰行要係今輪寫嘅；架機走咗或者今輪 ingest 失敗就唔推
MIN_ROWS = 2                  # 同一個 code 要有幾多行先信
COOLDOWN_MINUTES = 360        # 同一架機同一個 code 送到之後幾耐唔再送
MAX_PER_RUN = 3               # 一輪最多推幾架：feed 出事成批機變緊急 code 都唔會洗版


def emergency_code(raw_json):
    """raw_json（字串或者 dict）入面嘅 squawk 係緊急 code 就回個 code，否則 None。"""
    if isinstance(raw_json, str):
        try:
            raw_json = json.loads(raw_json)
        except ValueError:
            return None
    if not isinstance(raw_json, dict):
        return None
    code = str(raw_json.get('squawk') or '').strip()
    return code if code in SQUAWKS else None


def _parse(seen_at):
    try:
        dt = datetime.fromisoformat(seen_at)
    except (TypeError, ValueError):
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def pick_alerts(rows, now):
    """由近 WINDOW_SECONDS 嘅 row 揀出應該通知嘅機。

    rows：`(icao, flight, seen_at, alt_baro, raw_json)`，次序唔拘。
    回 `[{'icao', 'flight', 'code', 'alt_baro', 'seen_at'}]`，按 icao 排，最多 MAX_PER_RUN 架。
    """
    by_icao = {}
    for icao, flight, seen_at, alt_baro, raw_json in rows:
        when = _parse(seen_at)
        if when is None or not icao:
            continue
        by_icao.setdefault(icao, []).append((when, flight, alt_baro, emergency_code(raw_json)))

    alerts = []
    for icao in sorted(by_icao):
        history = sorted(by_icao[icao], key=lambda r: r[0], reverse=True)
        when, _, alt_baro, code = history[0]
        if code is None or (now - when).total_seconds() > FRESH_SECONDS:
            continue
        if sum(1 for row in history if row[3] == code) < MIN_ROWS:
            continue
        # callsign 唔係每個訊息都有：攞最近一行有 callsign 嘅
        flight = next(((f or '').strip() for _, f, _, _ in history if (f or '').strip()), None)
        alerts.append({'icao': icao, 'flight': flight, 'code': code,
                       'alt_baro': alt_baro, 'seen_at': when.isoformat()})
    return alerts[:MAX_PER_RUN]


def recent_rows(now):
    """近 WINDOW_SECONDS 入面，可能有緊急 squawk 嘅 raw row。

    LIKE 只係粗篩（平時 0 行），啱唔啱由 emergency_code() 解 JSON 決定。
    界線帶 6 位微秒先可以同 seen_at 字串比（見 raw_archive.iso_bound）。
    """
    cutoff = (now - timedelta(seconds=WINDOW_SECONDS)).isoformat(timespec='microseconds')
    patterns = [f'%"{code}"%' for code in sorted(SQUAWKS)]
    with connection.cursor() as cur:
        cur.execute(
            'SELECT icao, flight, seen_at, alt_baro, raw_json FROM sightings_raw '
            'WHERE seen_at >= %s AND (' + ' OR '.join(['raw_json LIKE %s'] * len(patterns)) + ')',
            [cutoff, *patterns],
        )
        return cur.fetchall()


def callsign_route(flight):
    """callsign → 航線字串（`callsign_routes`，例如「Tokyo (HND)>Fukuoka (FUK)」）；冇就 None。"""
    key = vrs_routes.normalise_callsign(flight)
    if not key:
        return None
    with connection.cursor() as cur:
        cur.execute('SELECT from_airport, to_airport FROM callsign_routes WHERE callsign = %s', [key])
        row = cur.fetchone()
    if not row or not (row[0] or row[1]):
        return None
    return f'{row[0]}>{row[1]}' if row[0] and row[1] else (row[0] or row[1])


def aircraft_details(icao, flight):
    """push 用嘅補充資料：`(registration, aircraft_type, 航線字串)`，冇就 None。"""
    registration = aircraft_type = None
    with connection.cursor() as cur:
        cur.execute('SELECT registration, aircraft_type FROM aircraft_registry_cache WHERE icao = %s',
                    [icao])
        row = cur.fetchone()
        if row:
            registration, aircraft_type = (row[0] or None), (row[1] or None)
    return registration, aircraft_type, callsign_route(flight)


def message(alert, registration=None, aircraft_type=None, route=None):
    """例：「⚠ SQUAWK 7700 緊急情況 · JAL123 | JA123A | B738 | 8,500 ft | Tokyo (HND)>Fukuoka (FUK)」。

    冇 callsign 就用 hex（大楷）認機；冇嘅欄位直接唔寫。
    """
    hex_label = alert['icao'].upper()
    parts = [alert.get('flight') or hex_label]
    if registration:
        parts.append(registration)
    elif parts[0] != hex_label:
        parts.append(hex_label)
    if aircraft_type:
        parts.append(aircraft_type)
    alt = alert.get('alt_baro')
    if isinstance(alt, (int, float)):
        parts.append(f'{alt:,.0f} ft')
    if route:
        parts.append(route)
    return f"⚠ SQUAWK {alert['code']} {SQUAWKS[alert['code']]} · " + ' | '.join(parts)
