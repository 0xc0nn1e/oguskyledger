"""就嚟飛過預告：一個呼號大約幾時飛過。純統計，只用呢部接收機自己見過嘅嘢。

每個呼號每日攞一個時刻（samples 最多嗰個 pass 嘅中間時刻）。
- 預計時刻＝同一個班期季、近 28 日嘅圓形中位數；
- 範圍＝預計時刻 ± max(8 分鐘, BAND_K × MAD)；離線量過，班次有出現嘅話大約八成落入範圍
  （試過改用逐班誤差嘅八成位，闊度同覆蓋率差唔多，所以用簡單嗰個）；
- 近 14 日出現率低過七成嘅班次唔出預告；
- 前一程：同一架機之前嗰班通常係邊個呼號（近 28 日佔六成以上先算）。嗰班今日飛完，就知佢遲幾多，
  預計時刻跟住郁 BETA 倍。只啱來回飛嘅班次（約四分一常客），其他班次冇前一程可以睇。

一日嘅預告只用嗰日之前嘅資料（前一程就加埋當日已經飛完嘅班次），幾時計都一樣：
事後記低嘅「預測對實際」同當日網站出過嗰個一致。離線試過 gradient boosting，最多好 4%，所以冇用。
"""

import math
import statistics
from bisect import bisect_left, bisect_right
from collections import Counter, defaultdict

from forecast import health

MODEL_VERSION = 'pass-stat-1'
METHOD = 'season-median28+feeder'
LOOKBACK_DAYS = 28          # 用近幾多日嘅通過時刻
MIN_SAME_SEASON = 5         # 換季後：新季未夠咁多個觀測，就連舊季嘅一齊用（會標明）
PRESENCE_DAYS = 14          # 出現率睇近幾多日
MIN_PRESENCE = 0.7          # 出現率低過呢個數就唔出預告
BAND_K = 2.75               # 範圍半闊＝BAND_K × MAD…
MIN_HALF_WIDTH = 8          # …最少咁多分鐘
MATCH_BEFORE = 120 * health.MIN     # 「有出現」＝有同呼號嘅 pass，中間時刻喺預計時刻前 2 小時…
MATCH_AFTER = 180 * health.MIN      # …至後 3 小時之間
IRREGULAR_MIN = 90          # 差多過咁多分鐘當係唔規則（改咗時間），唔計入平均誤差，亦唔用嚟調整下一程
ACCURACY_DAYS = 28
RECENT = 3 * health.HOUR    # 清單保留啱啱過咗嘅班次幾耐（睇返準唔準）
HORIZON = 20 * health.HOUR  # 清單列到幾耐之後；連 RECENT 少過一日，每日一班嘅呼號唔會出兩次
NEXT_HOURS = 3              # 「未來幾個鐘預計有幾多班常客」

LINK_DAYS = 28              # 由近幾多日學「前一程係邊個呼號」
LINK_MAX_GAP = 8 * health.HOUR      # 同一架機兩個 pass 相隔多過咁耐，就唔當係前一程
LINK_SPAN = LINK_MAX_GAP + health.HOUR      # 前一程嘅預計時刻最多早過呢班幾耐（再早就係另一日嗰班）
LINK_SHARE = (3, 5)         # 前一程係同一個呼號嘅日子要佔六成（用整數比，唔用 float）
LINK_MIN_N = 5              # …而且呢個呼號最少見過咁多日
ADJUST_LEAD = 30 * health.MIN       # 前一程要喺預計時刻前咁耐之前飛完先用（之後就唔再郁個預告）
BETA = 0.6                  # 前一程遲 10 分鐘，呢班平均遲約 6 分鐘（離線量度）


def match_rule(callsign, rules):
    """`rules` 係 `[(label, [前綴…])]`（已啟用、callsign 類嘅 push 規則）；回第一條中嘅 label，冇就 None。"""
    name = callsign.upper()
    for label, prefixes in rules:
        if any(name.startswith(prefix) for prefix in prefixes):
            return label
    return None


def daily_legs(legs):
    """`legs` 係 `(呼號, first, last, samples, icao)`。回 `{日: {呼號: (時刻分鐘, icao, 前一程呼號或 None)}}`。

    每個（JST 日，呼號）揀 samples 最多嗰個 pass（同 `health.daily_minutes` 一樣）。
    前一程＝同一架機之前最近一個**唔同呼號**嘅 pass，要喺 LINK_MAX_GAP 之內完。
    """
    by_icao = defaultdict(list)
    for i, leg in enumerate(legs):
        if leg[4]:
            by_icao[leg[4]].append(i)
    feeder = {}             # legs 嘅位置 → 前一程呼號
    for rows in by_icao.values():
        rows.sort(key=lambda i: legs[i][1])
        for n, i in enumerate(rows):
            for j in reversed(rows[:n]):
                prev = legs[j][0]
                if legs[i][1] - legs[j][2] > LINK_MAX_GAP:
                    break
                if prev and prev != legs[i][0] and prev.isalnum():
                    feeder[i] = prev
                    break
    best = {}
    for i, (callsign, first, last, samples, icao) in enumerate(legs):
        if not callsign or not callsign.isalnum():
            continue
        mid = (first + last) / 2 + health.JST_OFFSET
        key = (int(mid // health.DAY), callsign)
        prev = best.get(key)
        if prev is None or samples > prev[0]:
            best[key] = (samples, (mid % health.DAY) / health.MIN, icao, feeder.get(i))
    by_day = defaultdict(dict)
    for (day, callsign), entry in best.items():
        by_day[day][callsign] = entry[1:]
    return by_day


def estimate(day, by_day, callsign, season_day, skip=()):
    """`callsign` 喺目標日 `day` 嘅預告；近 PRESENCE_DAYS 日出現率唔夠就回 None。

    `by_day` 係 `daily_legs()` 嘅結果；`skip` 係唔計出現率嘅日子（壞日：收唔到唔等於冇飛；
    計聽日嗰陣仲有今日：未過完）；`season_day` 係目標日所屬班期季嘅第一日。
    回 `eta`（epoch 秒）、`half_min`、`p`、`n_obs`、`cross_season`。
    """
    recent = [d for d in range(day - PRESENCE_DAYS, day) if d not in skip]
    if not recent:
        return None
    p = sum(1 for d in recent if callsign in by_day.get(d, ())) / len(recent)
    if p < MIN_PRESENCE:
        return None
    seen = [(d, by_day[d][callsign][0]) for d in range(day - LOOKBACK_DAYS, day) if callsign in by_day.get(d, ())]
    same = [minute for d, minute in seen if d >= season_day]
    cross = len(same) < MIN_SAME_SEASON and len(same) < len(seen)
    used = [minute for _d, minute in seen] if cross else same
    centre = health.circular_median(used)
    return {'eta': health.day_start(day) + round(centre * health.MIN),
            'half_min': half_width([abs(((minute - centre + 720) % 1440) - 720) for minute in used]),
            'p': round(p, 2), 'n_obs': len(used), 'cross_season': cross}


def half_width(deviations):
    """範圍半闊（分鐘）。`deviations` 係每個觀測離中位數幾遠。"""
    return max(MIN_HALF_WIDTH, math.ceil(BAND_K * statistics.median(deviations)))


def build_day(day, by_day, season_day, skip=()):
    """目標日全部夠出現率嘅呼號嘅預告：`{呼號: estimate}`。"""
    candidates = set()
    for d in range(day - PRESENCE_DAYS, day):
        candidates.update(by_day.get(d, ()))
    out = {}
    for callsign in sorted(candidates):
        est = estimate(day, by_day, callsign, season_day, skip)
        if est:
            out[callsign] = est
    return out


def build_links(day, by_day):
    """目標日用嘅前一程表 `{呼號: 前一程呼號}`，由之前 LINK_DAYS 日學。"""
    seen = Counter()
    feeders = defaultdict(Counter)
    for d in range(day - LINK_DAYS, day):
        for callsign, (_minute, _icao, feeder) in by_day.get(d, {}).items():
            seen[callsign] += 1
            if feeder:
                feeders[callsign][feeder] += 1
    num, den = LINK_SHARE
    links = {}
    for callsign, counts in feeders.items():
        n, feeder = max((n, name) for name, n in counts.items())
        if seen[callsign] >= LINK_MIN_N and n * den >= num * seen[callsign]:
            links[callsign] = feeder
    return links


def index_passes(legs):
    """`{呼號: 已按中間時刻排序嘅 (中間時刻, last, icao)}`。"""
    index = defaultdict(list)
    for callsign, first, last, _samples, icao in legs:
        if callsign:
            index[callsign].append(((first + last) / 2, last, icao))
    for rows in index.values():
        rows.sort()
    return index


def match(eta, callsign, index):
    """離預計時刻最近、中間時刻喺 [eta − MATCH_BEFORE, eta + MATCH_AFTER] 入面嘅 pass；冇就 None。"""
    rows = index.get(callsign) or []
    mids = [row[0] for row in rows]
    window = rows[bisect_left(mids, eta - MATCH_BEFORE):bisect_right(mids, eta + MATCH_AFTER)]
    return min(window, key=lambda row: abs(row[0] - eta), default=None)


def adjust(callsign, est, links, estimates, index):
    """前一程已經飛完 → 調整後嘅預計時刻同前一程資料；冇得調整就回 `(est['eta'], None)`。

    `estimates` 係 `[{呼號: estimate}, …]`（幾日嘅預告）：前一程用呢班之前 LINK_SPAN 內最遲嗰個預計時刻。
    """
    feeder = links.get(callsign)
    etas = [day[feeder]['eta'] for day in estimates
            if feeder in day and est['eta'] - LINK_SPAN <= day[feeder]['eta'] < est['eta']]
    if not etas:
        return est['eta'], None
    seen = match(max(etas), feeder, index)
    if seen is None or seen[1] > est['eta'] - ADJUST_LEAD:
        return est['eta'], None
    dev = (seen[0] - max(etas)) / health.MIN
    if abs(dev) > IRREGULAR_MIN:
        return est['eta'], None
    return (est['eta'] + round(BETA * dev) * health.MIN,
            {'callsign': feeder, 'dev_min': round(dev), 'icao': seen[2]})


def status(eta, half_min, callsign, index, now):
    """`('seen', 中間時刻)`／`('overdue', None)`（過咗範圍都未見）／`('upcoming', None)`。"""
    seen = match(eta, callsign, index)
    if seen is not None:
        return 'seen', seen[0]
    return ('overdue' if now > eta + half_min * health.MIN else 'upcoming'), None


def is_dark(eta, half_min, gaps):
    """預計範圍撞正斷線（冇任何 pass 嘅時段長過 HOLD_GAP）：嗰班見唔到唔關預告事。"""
    lo, hi = eta - half_min * health.MIN, eta + half_min * health.MIN
    return any(end - start >= health.HOLD_GAP and start < hi and end > lo for start, end in gaps)


def log_record(day, callsign, est, eta, feeder, index, dark):
    """一個（日，呼號）嘅預測對實際（pass-log.jsonl 嘅一行；時間係 epoch 秒，寫檔嗰邊轉 ISO）。"""
    seen = match(eta, callsign, index)
    err = None if seen is None else round((seen[0] - eta) / health.MIN, 1)
    return {'date': health.day_name(day), 'callsign': callsign, 'eta': eta, 'half_min': est['half_min'],
            'p': est['p'], 'n_obs': est['n_obs'], 'feeder': feeder and feeder['callsign'],
            'feeder_dev_min': feeder and feeder['dev_min'],
            'actual': seen and seen[0], 'err_min': err,
            'inside': err is not None and abs(err) <= est['half_min'], 'dark': bool(dark)}


def _summary(rows):
    shown = [r for r in rows if r.get('err_min') is not None]
    regular = [abs(r['err_min']) for r in shown if abs(r['err_min']) <= IRREGULAR_MIN]
    return {'n': len(rows), 'shown': len(shown),
            'mae_min': round(statistics.fmean(regular), 1) if regular else None,
            'within_band': round(sum(1 for r in shown if r.get('inside')) / len(shown), 3) if shown else None,
            'no_show': round(1 - len(shown) / len(rows), 3)}


def accuracy(log, today, callsigns=None):
    """近 ACCURACY_DAYS 日嘅準確度（`callsigns` 有就淨係計嗰啲呼號）；冇紀錄回 None。

    撞正斷線嘅唔計。`within_band`、`mae_min` 淨係計有出現嘅班次；冇出現嘅比例另外喺 `no_show`。
    """
    rows = {}
    for record in log:
        try:
            day = health.day_from_name(record['date'])
            key = (day, record['callsign'])
        except (KeyError, TypeError, ValueError):
            continue
        if today - ACCURACY_DAYS <= day < today and (callsigns is None or key[1] in callsigns):
            rows[key] = record
    rows = [record for record in rows.values() if not record.get('dark')]
    if not rows:
        return None
    by_callsign = defaultdict(list)
    for record in rows:
        by_callsign[record['callsign']].append(record)
    return {**_summary(rows), 'by_callsign': {name: _summary(group) for name, group in sorted(by_callsign.items())}}
