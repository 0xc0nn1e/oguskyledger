"""單一 pass 嘅航跡由邊度嚟：`sightings_raw`（每分鐘一點，MySQL 只留 30 日），
或者接收機歷史鏡像（`data/globe_history/`，每 15 秒一點，由 2026-04 起）。

成個 pass 嘅位置只會由一個來源出，唔會逐點溝埋：兩邊嘅時間基準唔同（鏡像係 15 秒時間片嘅開始，
raw 係 ingest 嗰一刻），溝埋條線會前後跳。用鏡像嗰陣，raw 入面鏡像冇嘅樣本照留（睇 `_merge`）。
點嘅形狀兩邊一樣：`{ts, alt, gs, lat, lon}`。
"""

from datetime import datetime, timedelta

from django.conf import settings

from src import raw_archive
from src.feed_filters import clean_alt_baro, clean_gs
from tracking.services import globe_history, globe_sync, queries

HEATMAP_EDGE = timedelta(seconds=15)    # 鏡像嘅時間係時間片開始：pass 頭一格要放寬一格
RAW_STEP, HEATMAP_STEP = 60, 15         # 兩個來源大約幾多秒一點（前端顯示用）


def track_mode(request):
    """呢個 request 可以用邊個來源：`auto`／`fallback`／`off`（config `globe_history.track_source`）。

    未登入而 `globe_history.public` 冇開一律 `off`：訪客見到嘅同以前一樣，淨係 30 日內嘅 raw。
    鏡像有成 8 個月、點又密 3 倍，夾埋反推接收機位置易過 raw，所以公開與否係獨立開關。
    """
    cfg = globe_sync.mirror_settings(settings.PLANE_HISTORY)
    if not cfg['public'] and not request.user.is_authenticated:
        return 'off'
    return cfg['track_source']


def _result(points, source, step):
    if not points:
        return {'points': [], 'source': 'none', 'step': None}
    return {'points': points, 'source': source, 'step': step}


def _merge(points, raw):
    """鏡像嘅點做主體，補返 raw 入面鏡像冇嘅樣本，順時間排。

    鏡像淨係有「有座標」嘅點；raw 仲有收到訊號但冇解到位置嘅樣本（約四分一，多數喺 pass 頭尾），
    嗰啲有高度同速度，唔補返 profile 圖會短咗。補兩種：冇座標嘅（畫唔上地圖，唔會令條線前後跳），
    同埋時間喺鏡像頭尾之外嘅（尾要過埋最後一個時間片，即係 +15 秒）。
    """
    first = datetime.fromisoformat(points[0]['ts'])
    last = datetime.fromisoformat(points[-1]['ts']) + HEATMAP_EDGE
    rows = [(datetime.fromisoformat(p['ts']), p) for p in points]
    for p in raw:
        ts = datetime.fromisoformat(p['ts'])
        if p['lat'] is None or p['lon'] is None or ts < first or ts >= last:
            rows.append((ts, p))
    rows.sort(key=lambda row: row[0])
    return [p for _ts, p in rows]


def get_track(icao, start, end, mode='auto'):
    """`[start, end]`（aware datetime）入面一架機嘅航跡。回 `{'points', 'source', 'step'}`。

    - `off`：淨係 raw。
    - `fallback`：raw 有就用 raw，冇先用鏡像。
    - `auto`：raw 冇就用鏡像；raw 有嘅話，要窗口入面每個半小時都有鏡像檔、而且鏡像嘅位置唔少過 raw
      有座標嘅樣本先用鏡像（今日／尋日鏡像未齊，同埋冇定位嘅機鏡像冇嘢，呢兩種都留返用 raw）。
    """
    # seen_at 係 utf8mb4_unicode_ci 字串：界線一定要帶 6 位微秒（睇 raw_archive.iso_bound）
    raw = queries.query_aircraft_track(icao, raw_archive.iso_bound(start), raw_archive.iso_bound(end))
    if mode == 'off' or (mode == 'fallback' and raw):
        return _result(raw, 'raw', RAW_STEP)
    points, info = globe_history.track(icao, start - HEATMAP_EDGE, end)
    for point in points:    # 同 ingest 用同一套合理範圍，超出當冇
        point['alt'] = clean_alt_baro(point['alt'])
        point['gs'] = clean_gs(point['gs'])
    if not raw:
        return _result(points, 'heatmap', HEATMAP_STEP)
    located = sum(1 for p in raw if p['lat'] is not None and p['lon'] is not None)
    if points and info['files'] == info['slots'] and len(points) >= located:
        return _result(_merge(points, raw), 'heatmap', HEATMAP_STEP)
    return _result(raw, 'raw', RAW_STEP)


def _since(request):
    return None if track_mode(request) == 'off' else globe_history.first_day()


def track_since(request):
    """鏡像由幾時開始有（ISO UTC，同 pass 嘅 `first_seen` 一樣寫法）；呢個 request 用唔到鏡像就 None。"""
    day = _since(request)
    return raw_archive.iso_bound(raw_archive.day_start(day)) if day else None


def track_since_day(request):
    """同上，但係 JST 日（`/details` 日曆用）。"""
    day = _since(request)
    return raw_archive.day_start(day).astimezone(queries.JST).strftime('%Y-%m-%d') if day else None
