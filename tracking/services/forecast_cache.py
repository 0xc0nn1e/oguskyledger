"""讀 forecast job 嘅輸出（`data/ml/*.json`）。

job（`python -m forecast tick`，launchd 每 5 分鐘）負責計同寫，Django 只係讀，做法同
`stats_cache` 一樣：web request 唔會跑任何預測，job 停咗個檔自然過期，網站當冇資料。
"""

import json
from datetime import datetime, timezone
from pathlib import Path

from django.conf import settings

from forecast import SCHEMA

ML_DIR = Path(settings.BASE_DIR) / 'data' / 'ml'
FILES = {'health': 'health.json', 'traffic': 'traffic.json', 'winds': 'winds.json',
         'passes': 'pass-forecast.json', 'dest': 'dest.json'}
# 過咗咁多分鐘冇更新就當冇資料（job 每 5 分鐘寫一次；預測一日先變一次、風係幾個鐘嘅中位數，可以寬啲；
# 飛過預告有「已飛過／未見」嘅狀態，舊咗會誤導，同健康度一樣緊；估目的地一個鐘先重建一次，
# 估嘅又係已經飛過嘅班次，job 停一陣唔會令佢變錯，寬到一日）
MAX_AGE_MIN = {'health': 20, 'traffic': 60, 'winds': 60, 'passes': 20, 'dest': 26 * 60}
# health.json 咁耐冇更新，就當個 job 停咗，由 healthcheck_alert 提
JOB_STALE_MIN = 60
# 未登入唔畀嘅欄位：邊啲常客未見（可以睇得出邊個方向收唔到）
PRIVATE_HEALTH_KEYS = ('missing',)
# dest.json 入面唔交畀 /api/forecast 嘅欄位：逐個 pass 嘅估計（幾千項，單機頁逐行加）同 job 自己記嘅嘢
DEST_INTERNAL_KEYS = ('estimates', 'built_hour', 'day', 'logged_through')

_MEMORY = {}


class ForecastUnavailable(Exception):
    """輸出未生成、壞咗、格式版本唔啱，或者太耐冇更新。`age_min` 係舊咗幾耐（唔知就 None）。"""

    def __init__(self, reason, age_min=None):
        super().__init__(reason)
        self.age_min = age_min


def _read(name):
    """讀檔，相同 mtime 重用上次 parse 好嘅結果。"""
    path = ML_DIR / FILES[name]
    try:
        mtime = path.stat().st_mtime_ns
    except OSError as exc:
        raise ForecastUnavailable('未生成') from exc
    cached = _MEMORY.get(name)
    if cached and cached[0] == mtime:
        return cached[1]
    try:
        doc = json.loads(path.read_text(encoding='utf-8'))
        generated = datetime.fromisoformat(doc['generated_at'].replace('Z', '+00:00'))
    except (OSError, ValueError, KeyError, TypeError, AttributeError) as exc:
        raise ForecastUnavailable('讀取失敗') from exc
    if doc.get('schema') != SCHEMA:
        raise ForecastUnavailable('格式版本唔啱')
    _MEMORY[name] = (mtime, (doc, generated))
    return doc, generated


def load(name, now=None):
    """回一份新鮮嘅輸出；唔得就 raise ForecastUnavailable。"""
    doc, generated = _read(name)
    age_min = ((now or datetime.now(timezone.utc)) - generated).total_seconds() / 60
    if age_min > MAX_AGE_MIN[name]:
        raise ForecastUnavailable('過期', age_min=age_min)
    return doc


def get(name, now=None):
    """同 load()，但冇資料就回 None（面板直接收埋）。"""
    try:
        return load(name, now)
    except ForecastUnavailable:
        return None


def public_health(doc, authenticated):
    """交畀 API 嘅健康度：未登入就拎走 PRIVATE_HEALTH_KEYS。"""
    if doc is None or authenticated:
        return doc
    return {key: value for key, value in doc.items() if key not in PRIVATE_HEALTH_KEYS}


def public_passes(doc, authenticated):
    """交畀 API 嘅飛過預告：列嘅係符合 push 規則嘅班次（即係用戶留意緊邊啲機），登入咗先有。"""
    return doc if authenticated else None


def dest_published(plane_history):
    """`config.json` 嘅 `forecast.dest.publish`：估計目的地公開未。預設未（影子期：登入咗先見到）。"""
    cfg = (plane_history.get('forecast') or {}).get('dest') or {}
    return bool(cfg.get('publish'))


def visible_dest(plane_history, authenticated, now=None):
    """呢個訪客睇得嘅估目的地輸出：`(doc, 公開未)`。未公開而又未登入，或者冇資料，doc 就係 None。"""
    published = dest_published(plane_history)
    return (get('dest', now) if authenticated or published else None), published


def dest_summary(doc, published):
    """交畀 /api/forecast 嘅估目的地摘要（冇逐個 pass 嘅估計），加埋公開未。"""
    if doc is None:
        return None
    return {**{key: value for key, value in doc.items() if key not in DEST_INTERNAL_KEYS},
            'published': published}


def add_dest_estimates(rows, icao, doc):
    """喺冇目的地嘅 pass 行加 `dest_est`（`{'region', 'source'}`）；回加咗幾多行。

    係另一個欄位：`to_airport` 照舊淨係放真航線，估計永遠唔會寫入去。
    """
    estimates = (doc or {}).get('estimates') or {}
    icao = (icao or '').strip().lower()
    added = 0
    for row in rows:
        found = None if row.get('to_airport') else estimates.get(f"{icao}|{row.get('first_seen')}")
        if found:
            row['dest_est'] = {'region': found[0], 'source': found[1]}
            added += 1
    return added


def forecast_settings(plane_history):
    """`config.json` 嘅 `forecast` block（全部預設關）。"""
    cfg = plane_history.get('forecast') or {}
    return {'enabled': bool(cfg.get('enabled')), 'reception_alert': bool(cfg.get('reception_alert'))}


def reception_problem(plane_history, now=None):
    """畀 healthcheck_alert：`(接收問題, job 問題)`，冇事就係 None。

    `forecast.enabled` 冇開就兩樣都唔查。接收問題要 `forecast.reception_alert` 開咗先回
    （未開即係影子模式：job 照計照記，唔推送）。
    """
    cfg = forecast_settings(plane_history)
    if not cfg['enabled']:
        return None, None
    try:
        doc = load('health', now)
    except ForecastUnavailable as e:
        if e.age_min is not None and e.age_min < JOB_STALE_MIN:
            return None, None
        detail = f'已 {e.age_min:.0f} 分鐘冇更新' if e.age_min is not None else str(e)
        return None, f'forecast job 停咗：health.json {detail} · 睇 data/forecast.log'
    alert = doc.get('alert') or {}
    if cfg['reception_alert'] and alert.get('active') and alert.get('message'):
        return alert['message'], None
    return None, None
