"""全歷史接收範圍：由接收機歷史鏡像（`data/globe_history/`）逐日計每個方位最遠收到幾遠。

`queries.query_coverage` 淨係計到 MySQL 仲留住嗰 30 日嘅 raw；鏡像由 2026-04 起，每日聚合一次
（一日 48 個 slot 齊咗先計，計咗就唔使再改）存落 `data/coverage-history.json`，`all_time()` 再砌成
同 `query_coverage` 一樣形狀嘅 payload。

同 `query_coverage` 一樣計兩份：`public` 用化整咗嘅圓心（成個計算唔掂真座標，原因睇嗰邊嘅 docstring），
`exact` 用接收機真座標、淨係登入咗先攞到。個檔喺 `data/`，唔入 git、web 唔會直接 serve。
"""

import heapq
import json
import time
from datetime import datetime, timezone
from math import asin, atan2, cos, degrees, radians, sin, sqrt
from pathlib import Path

from src.feed_filters import MAX_GS_KT
from tracking.services import globe_heatmap, globe_history
from tracking.services.json_snapshot import write_json_atomic
from tracking.services.queries import COVERAGE_MAX_KM, COVERAGE_PUBLIC_GRID_DEG

HISTORY_PATH = Path(__file__).resolve().parents[2] / 'data' / 'coverage-history.json'
VERSION = 1
BUCKETS = 16
EARTH_RADIUS_KM = 6370.986      # 同 MySQL ST_Distance_Sphere 預設半徑一樣：30 日圖同全歷史先對得上
PAIR_GAP_S = 120                # 同一架機前後兩點最多隔幾耐先算互相印證
# heatmap 每格記嘅係「嗰刻手上最新嘅位置」，可以舊成一格（15 秒）咁耐：兩格之間真正相隔嘅時間
# 最長係格距 + 15 秒。推算速度用最長嗰個時間計（即係速度嘅下限），連下限都超標先當係跳點；
# 否則訊號弱、位置疏嘅遠機（正正係決定最遠距離嗰啲）會俾人當雜訊篩走。
SLICE_SLACK_S = 15


def centres(plane_history):
    """`{'public': (lat, lon), 'exact': (lat, lon)}`；`receiver.lat` / `lon` 未設定回 None。"""
    rx = plane_history.get('receiver') or {}
    lat, lon = rx.get('lat'), rx.get('lon')
    if lat is None or lon is None:
        return None
    grid = COVERAGE_PUBLIC_GRID_DEG
    return {'public': (round(lat / grid) * grid, round(lon / grid) * grid), 'exact': (lat, lon)}


def bucket_of(bearing):
    """方位角（度）→ 16 方位嘅格，0 = 正北居中。同 `query_coverage` 嗰條 SQL 同一條式。"""
    return int(((bearing + 371.25) % 360) // 22.5) % BUCKETS


def distance_bearing(centre_lat, centre_lon, lat, lon):
    """由圓心去一點嘅 `(km, 方位角度數 -180…180)`；入嚟嘅係度數。"""
    lat1, lon1, lat2, lon2 = radians(centre_lat), radians(centre_lon), radians(lat), radians(lon)
    dlon = lon2 - lon1
    a = sin((lat2 - lat1) / 2) ** 2 + cos(lat1) * cos(lat2) * sin(dlon / 2) ** 2
    bearing = degrees(atan2(sin(dlon) * cos(lat2), cos(lat1) * sin(lat2) - sin(lat1) * cos(lat2) * cos(dlon)))
    return 2 * EARTH_RADIUS_KM * asin(min(1.0, sqrt(a))), bearing


def aggregate_day(raws, centre_map, max_km=COVERAGE_MAX_KM):
    """一日嘅 heatmap（解壓後嘅 bytes，順時間）→ `{圓心名: {'n', 'km', 'km_raw'}}`，每樣 16 格。

    - `n`：嗰個方位有幾多個位置（15 秒一點）。
    - `km_raw`：最遠嗰一點，淨係隔走 `max_km` 以外嘅。
    - `km`：**有佐證**嘅最遠 —— 同一架機前後兩點（相隔唔過 `PAIR_GAP_S`、推算速度下限唔過
      `MAX_GS_KT`，睇 `SLICE_SLACK_S`；兩點都要喺 `max_km` 之內）互相印證，或者嗰個方位有第二架機
      都去到咁遠。單獨一個跳點（解碼錯嘅座標）唔計：全歷史係取最大值，一個錯點會永遠黐住。
      `km_raw` 照存，日後想換規則唔使重掃鏡像。
    """
    names = list(centre_map)
    count = {name: [0] * BUCKETS for name in names}
    farthest = {name: [0.0] * BUCKETS for name in names}
    paired = {name: [0.0] * BUCKETS for name in names}
    by_aircraft = {name: [{} for _ in range(BUCKETS)] for name in names}     # 每個方位：{機: 佢最遠去到幾遠}
    last = {}                                                                # 機 → (ts, lat, lon, {圓心名: (格, km)})
    for raw in raws:
        for ts, key, lat, lon, *_rest in globe_heatmap.positions(raw):
            here = {}
            for name, (centre_lat, centre_lon) in centre_map.items():
                km, bearing = distance_bearing(centre_lat, centre_lon, lat, lon)
                if km >= max_km:
                    continue
                bucket = bucket_of(bearing)
                count[name][bucket] += 1
                farthest[name][bucket] = max(farthest[name][bucket], km)
                seen = by_aircraft[name][bucket]
                seen[key] = max(seen.get(key, 0.0), km)
                here[name] = (bucket, km)
            prev = last.get(key)
            if prev is not None and 0 < ts - prev[0] <= PAIR_GAP_S:
                hours = (ts - prev[0] + SLICE_SLACK_S) / 3600
                if distance_bearing(prev[1], prev[2], lat, lon)[0] / hours / 1.852 <= MAX_GS_KT:
                    for name in names:
                        if name in prev[3] and name in here:
                            for bucket, km in (prev[3][name], here[name]):
                                paired[name][bucket] = max(paired[name][bucket], km)
            last[key] = (ts, lat, lon, here)
    out = {}
    for name in names:
        km = []
        for bucket in range(BUCKETS):
            top = heapq.nlargest(2, by_aircraft[name][bucket].values())
            km.append(round(max(paired[name][bucket], top[1] if len(top) > 1 else 0.0), 1))
        out[name] = {'n': count[name], 'km': km, 'km_raw': [round(value, 1) for value in farthest[name]]}
    return out


def _valid(history):
    return (isinstance(history, dict) and history.get('version') == VERSION
            and history.get('max_km') == COVERAGE_MAX_KM and isinstance(history.get('days'), dict))


def _entry_ok(entry):
    """一日一個圓心嘅聚合：`n` 同 `km` 各 16 個數。唔啱嘅當冇，唔好令成個統計 cache 計唔到。"""
    return (isinstance(entry, dict)
            and all(isinstance(entry.get(key), list) and len(entry[key]) == BUCKETS
                    and all(type(value) in (int, float) for value in entry[key]) for key in ('n', 'km')))


def _load(path):
    try:
        history = json.loads(Path(path).read_text(encoding='utf-8'))
    except (OSError, ValueError):
        return None
    return history if _valid(history) else None


def update(plane_history, root=None, path=None):
    """將鏡像入面齊咗而未計嘅日子計埋。回 `{'added', 'days', 'seconds'}`，或者 `{'skipped': 原因}`。

    舊檔讀唔到、版本或者 `max_km` 唔啱就由頭計過（成個鏡像大約半分鐘）。接收機搬咗位唔會自己知：
    舊日子係用當時 config 嘅座標計，要重計就將個檔改名再跑。
    """
    centre_map = centres(plane_history)
    if centre_map is None:
        return {'skipped': 'receiver.lat / receiver.lon 未設定'}
    path = Path(path) if path is not None else HISTORY_PATH
    started = time.monotonic()
    history = _load(path) or {'version': VERSION, 'max_km': COVERAGE_MAX_KM, 'days': {}}
    days = dict(history['days'])
    added = 0
    for day in globe_history.complete_days(root):
        files = len(globe_history.have_slots(day, root))
        known = days.get(day.isoformat())
        if isinstance(known, dict) and known.get('f') == files:
            continue        # 計過，而且之後冇補到新檔（--retry-bad 補返壞檔嗰日會重計）
        days[day.isoformat()] = {'f': files, **aggregate_day(globe_history.day_raws(day, root), centre_map)}
        added += 1
    if added:
        write_json_atomic(path, {'version': VERSION, 'max_km': COVERAGE_MAX_KM,
                                 'updated_at': datetime.now(timezone.utc).isoformat(),
                                 'days': dict(sorted(days.items()))})
    return {'added': added, 'days': len(days), 'seconds': round(time.monotonic() - started, 1)}


def all_time(which, recent=None, path=None):
    """全歷史覆蓋圖 payload（同 `query_coverage` 一樣形狀，多一個 `days`）；未有任何日子回 None。

    which：`public`（化整圓心，數字出整數）或者 `exact`。recent 係同一個圓心嘅 30 日 payload：
    逐個方位同佢取大，保證全歷史唔會細過 30 日嗰個（今日／尋日未入鏡像，而佐證規則又會輕微低估）。
    """
    history = _load(Path(path) if path is not None else HISTORY_PATH)
    entries = [(day, entry[which]) for day, entry in sorted((history or {}).get('days', {}).items())
               if _entry_ok(entry.get(which) if isinstance(entry, dict) else None)]
    if not entries:
        return None
    public = which == 'public'
    buckets, samples = [0.0] * BUCKETS, [0] * BUCKETS
    for _day, entry in entries:
        for bucket in range(BUCKETS):
            buckets[bucket] = max(buckets[bucket], entry['km'][bucket])
            samples[bucket] += entry['n'][bucket]
    if recent and len(recent.get('buckets') or ()) == BUCKETS:
        buckets = [max(km, other or 0.0) for km, other in zip(buckets, recent['buckets'], strict=True)]
    # 公開版圓心本身偏咗幾 km，出小數位只會扮準（同 query_coverage 一樣）
    buckets = [float(round(km)) if public else round(km, 1) for km in buckets]
    return {'buckets': buckets, 'samples': samples, 'max': max(buckets),
            'since': f'{entries[0][0]}T00:00:00+00:00', 'days': len(entries), 'approx': public}
