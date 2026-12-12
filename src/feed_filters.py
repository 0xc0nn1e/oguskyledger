"""接收機 aircraft.json 嘅 sanity 規則：ingest.py 寫入前用，healthcheck_alert 同 test 都會 import。

刻意冇 side effect、冇 DB：ingest.py 一 import 就會讀 config.json，test 唔想跟住讀。
"""

# aircraft.json 嘅 `now`（接收機時間，epoch 秒）同本機差超過呢個數，就當 feed 壞咗、成輪唔寫入。
# 試過接收機 JSON 凍結咗幾個鐘，ingest 照抄，砌出成批停留 540 分鐘嘅幽靈 pass。
MAX_FEED_SKEW_SECONDS = 120
# 每架機最後收到訊息（`seen`，秒）超過呢個數就唔寫入：已經飛走、仲留喺 JSON 嘅機。
MAX_SEEN_SECONDS = 60
# 氣壓高度合理範圍（ft）：試過讀到 101,500 ft；上限留到真高空無人機（Global Hawk ~52,000 ft）。
ALT_BARO_RANGE = (-2000, 60000)
# 對地速度合理上限（kt）：真實最高 694 kt（強 jet stream）；試過單一 sample 報 1,328 kt。
MAX_GS_KT = 800


class StaleFeedError(RuntimeError):
    """aircraft.json 過期，或者 now 欄位唔係數字。"""


def check_feed_fresh(payload, now_ts):
    """payload 嘅 now 同 now_ts 差太遠就 raise StaleFeedError。冇 now 欄位當正常（舊版 tar1090）。"""
    feed_now = payload.get('now') if isinstance(payload, dict) else None
    if feed_now is None:
        return
    try:
        skew = now_ts - float(feed_now)
    except (TypeError, ValueError):
        raise StaleFeedError(f'aircraft.json 嘅 now 唔係數字：{feed_now!r}') from None
    if abs(skew) > MAX_FEED_SKEW_SECONDS:
        raise StaleFeedError(f'aircraft.json 過期：now 同本機差 {skew:.0f} 秒')


def is_recent(aircraft):
    """`seen` 冇或者 <= MAX_SEEN_SECONDS 先寫入。"""
    seen = aircraft.get('seen')
    try:
        return seen is None or float(seen) <= MAX_SEEN_SECONDS
    except (TypeError, ValueError):
        return True


def _number(value):
    """數字先算；tar1090 落地會送 "ground"，bool 都唔當數字。"""
    return value if isinstance(value, (int, float)) and not isinstance(value, bool) else None


def clean_alt_baro(value):
    """超出合理範圍當 glitch 存 NULL（raw_json 照存原值），唔好污染 max / peak 統計。"""
    value = _number(value)
    low, high = ALT_BARO_RANGE
    return value if value is not None and low <= value <= high else None


def clean_gs(value):
    value = _number(value)
    return value if value is not None and 0 <= value <= MAX_GS_KT else None
