"""高空風：由飛機自己回報嘅風（接收機解出嚟嘅 `ws`／`wd`），按高度分層取向量中位數。純統計。

係觀測，唔係預測：每層要夠觀測數同夠多架機先出，唔夠就唔出，唔會補數。離線對過探空
（`analysis/winds.py`）：向量 RMSE 約 13 kt。品質篩選同嗰邊一樣：轉緊彎嘅機（roll 大）
推算出嚟嘅風唔準，太耐冇更新嘅唔要。
"""

import math
import statistics

from forecast import health

MODEL_VERSION = 'winds-stat-1'
METHOD = 'band-vector-median'
BAND_FT = 2000              # 每層幾厚
MIN_OBS = 20                # 一層最少幾多個觀測
MIN_AIRCRAFT = 5            # 一層最少幾多架機（防一架機話晒事）
WINDOWS_H = (6, 12, 24)     # 順序揀第一個夠層數嘅窗；夜晚機少會自動放大
MIN_BANDS = 6               # 合格層少過呢個數就試大啲嘅窗
STALE_AFTER = 3 * health.HOUR   # 最新觀測舊過咁耐就標明
DAILY_DAYS = 28             # 每日急流紀錄補返／顯示幾多日（MySQL 只留 30 日 raw，再早嘅日子唔齊）
JET_FLOOR_FT = 20000        # 急流只睇呢個高度以上
MAX_ROLL = 5.0              # 度；有 roll 先睇
MAX_SEEN = 10.0             # 秒；呢條訊息幾耐之前收到
MAX_SPEED = 250             # kt；再大當係解碼錯
MIN_ALT_FT = 1000
MIN_MACH_FOR_TEMP = 0.4     # 低速時推算嘅氣溫唔準


def _number(value):
    return value if isinstance(value, (int, float)) and not isinstance(value, bool) else None


def observation(ts, icao, alt_baro, raw):
    """一行 raw → `(時間, icao, 高度, u, v, 風速, 氣溫或 None)`；過唔到品質篩選回 None。

    u／v 係風嘅去向分量（向東、向北為正）；`wd` 係風嘅來向，所以要反轉。
    """
    if not isinstance(raw, dict):
        return None
    speed, direction, alt = _number(raw.get('ws')), _number(raw.get('wd')), _number(alt_baro)
    if speed is None or direction is None or alt is None:
        return None
    roll, seen = _number(raw.get('roll')), _number(raw.get('seen'))
    if alt <= MIN_ALT_FT or speed > MAX_SPEED or speed < 0:
        return None
    if speed == 0 and direction == 0:
        return None     # 有啲機冇風嘅資料就報 0／0（連 TAS 都冇），唔係真係無風
    if (roll is not None and abs(roll) >= MAX_ROLL) or (seen is not None and seen >= MAX_SEEN):
        return None
    mach, temp = _number(raw.get('mach')), _number(raw.get('oat'))
    if mach is None or mach < MIN_MACH_FOR_TEMP:
        temp = None
    angle = math.radians(direction)
    return ts, icao, alt, -speed * math.sin(angle), -speed * math.cos(angle), speed, temp


def profile(observations):
    """每層嘅風（低到高）：u、v 各自取中位數再砌返風速同來向。唔夠觀測或者唔夠機嘅層唔出。"""
    by_band = {}
    for obs in observations:
        by_band.setdefault(int(obs[2] // BAND_FT) * BAND_FT, []).append(obs)
    bands = []
    for alt in sorted(by_band):
        rows = by_band[alt]
        aircraft = len({row[1] for row in rows})
        if len(rows) < MIN_OBS or aircraft < MIN_AIRCRAFT:
            continue
        u, v = statistics.median(row[3] for row in rows), statistics.median(row[4] for row in rows)
        quartiles = statistics.quantiles([row[5] for row in rows], n=4)
        temps = [row[6] for row in rows if row[6] is not None]
        bands.append({'alt_ft': alt, 'n': len(rows), 'n_aircraft': aircraft,
                      'speed_kt': round(math.hypot(u, v)),
                      'dir_deg': round(math.degrees(math.atan2(-u, -v))) % 360,
                      'speed_p25': round(quartiles[0]), 'speed_p75': round(quartiles[2]),
                      'temp_c': round(statistics.median(temps)) if len(temps) >= MIN_OBS else None})
    return bands


def jet(bands):
    """急流＝JET_FLOOR_FT 以上風速最大嗰層；冇合格層回 None。"""
    high = [band for band in bands if band['alt_ft'] >= JET_FLOOR_FT]
    if not high:
        return None
    top = max(high, key=lambda band: band['speed_kt'])
    return {'speed_kt': top['speed_kt'], 'alt_ft': top['alt_ft'], 'dir_deg': top['dir_deg']}


def current(observations, now):
    """而家嘅剖面：順序試 WINDOWS_H，第一個有 MIN_BANDS 層嘅就用；全部唔夠就用最大嗰個窗有嘅。"""
    hours, used, bands = WINDOWS_H[-1], [], []
    for hours in WINDOWS_H:
        used = [obs for obs in observations if now - hours * health.HOUR <= obs[0] <= now]
        bands = profile(used)
        if len(bands) >= MIN_BANDS:
            break
    latest = max((obs[0] for obs in used), default=None)
    return {'window_h': hours, 'bands': bands, 'jet': jet(bands), 'n_obs': len(used),
            'n_aircraft': len({obs[1] for obs in used}), 'latest': latest,
            'stale': latest is None or now - latest > STALE_AFTER,
            'quality': 'ok' if len(bands) >= MIN_BANDS else 'sparse' if bands else 'none'}


def daily_record(day, observations):
    """一個 JST 日嘅紀錄（winds-daily.jsonl 嘅一行）：全日剖面有幾多層、急流幾強。"""
    bands = profile(observations)
    top = jet(bands) or {}
    return {'date': health.day_name(day), 'n_obs': len(observations),
            'n_aircraft': len({obs[1] for obs in observations}), 'bands': len(bands),
            'jet_kt': top.get('speed_kt'), 'jet_alt_ft': top.get('alt_ft'), 'jet_dir': top.get('dir_deg')}
