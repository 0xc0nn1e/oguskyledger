"""接收健康度：呢段時間應該見到嘅常客，實際見到幾多。

`healthcheck_alert` 嗰條「60 分鐘冇 row」規則睇唔到「row 照入但收得差」：天線、饋線
或者接收機軟件出事嗰陣，近嘅機照樣收到，遠嘅常客就靜靜哋唔見咗（2026 年 10 月尾同
11 月初兩次都係咁，每次幾日，舊規則完全冇響）。呢度用純統計補返，唔用 ML：

- 常客＝參考日見過七成以上日數嘅呼號，每個有慣常通過時刻（圓形中位數）同出現機率 p。
  參考日係之前 28 日入面最近 14 個「唔係壞日」嘅日子：壞日唔跳過嘅話，連續收得差
  幾日之後基線會跟住縮，之後就再認唔出。
- 分數＝窗入面見到嘅常客數 ÷ 應見數（Σp）。
- 淨係常客少咗未必係接收問題（換季、颱風停飛），所以要流量（尾 60 分鐘新 pass 數
  對比前幾個星期同一時刻）都跌先算「收訊差」。
- 完全斷線（45 分鐘以上冇任何 pass）交返畀舊規則：窗入面有斷線就凍結狀態，唔好兩條
  規則為同一件事各嗌一次。

時間一律 epoch 秒。「日」用 JST 日序數（由 1970-01-01 起計第幾日）：日本冇夏令時間，
直接加 9 小時就得。pass 用 `(呼號或 None, first_seen, last_seen, samples)`。
"""

import math
import statistics
from bisect import bisect_left, bisect_right
from collections import defaultdict
from datetime import date

from forecast.runtime import iso

MIN = 60
HOUR = 3600
DAY = 86400
JST_OFFSET = 9 * HOUR
_EPOCH_ORDINAL = date(1970, 1, 1).toordinal()

# 常客基線
REF_LOOKBACK_DAYS = 28      # 最多睇返幾多日搵參考日
REF_DAYS = 14               # 用幾多個參考日
REF_MIN_DAYS = 10           # 唔係壞日嘅參考日少過呢個數，就唔跳壞日（防止自己鎖死）
REGULAR_SHARE = (10, 14)    # 參考日入面見過呢個比例先算常客（14 日見 10 日）

# 每個 tick 嘅評估
SLACK = 30 * MIN            # 預期時刻過咗咁耐先計（常客遲到嘅 P95 約 33 分鐘）
WINDOWS = (120 * MIN, 180 * MIN, 360 * MIN)   # 順序揀第一個應見數夠嘅窗；夜晚會自動放大
E_MIN = 30.0                # 窗入面應見數（Σp）少過呢個數就唔評估
SEEN_BEFORE = 90 * MIN      # 「見到」＝有同呼號嘅 pass 喺預期時刻前 90 分鐘之後先完…
SEEN_AFTER = 180 * MIN      # …而且喺預期時刻後 180 分鐘之前開始

# 狀態機
ENTER_BELOW = 0.60          # 分數低過呢個數（兼流量確認）持續 SUSTAIN → degraded
EXIT_ABOVE = 0.85           # 分數返到呢個數持續 SUSTAIN → ok
WATCH_BELOW = 0.85          # 分數低過呢個數持續 SUSTAIN → watch（淨係網站顯示，唔推送）
SUSTAIN = 45 * MIN
VOLUME_CONFIRM_BELOW = 0.80  # 流量比低過呢個數先算確認；冇參考就當符合
HOLD_GAP = 45 * MIN         # 窗入面有咁長嘅斷線就凍結狀態
TICK_GAP_RESET = 20 * MIN   # 兩個 tick 相隔超過咁耐（瞓咗、重開機）就重新計持續時間

# 流量參考
VOLUME_WEEKS = 6            # 最多睇返幾多個星期嘅同一日
VOLUME_REFS = 4             # 用最近幾多個
VOLUME_MIN_REFS = 2

# 壞日：收訊差＋斷線合共咁耐，嗰日就唔做之後嘅參考
BAD_DAY = 180 * MIN

HISTORY_STEP = 15 * MIN     # health.json 入面嘅 24 小時走勢，幾耐一點
HISTORY_SPAN = 24 * HOUR
MISSING_MAX = 60            # health.json 最多列幾多個未見嘅常客

THRESHOLDS = {
    'enter_below': ENTER_BELOW, 'exit_above': EXIT_ABOVE, 'watch_below': WATCH_BELOW,
    'sustain_min': SUSTAIN // MIN, 'volume_confirm_below': VOLUME_CONFIRM_BELOW,
    'e_min': E_MIN, 'hold_gap_min': HOLD_GAP // MIN,
}


# ---------------------------------------------------------------- 日子

def jday(ts):
    """epoch 秒 → JST 日序數。"""
    return int((ts + JST_OFFSET) // DAY)


def day_start(day):
    """JST 日序數 → 嗰日 00:00 JST 嘅 epoch 秒。"""
    return day * DAY - JST_OFFSET


def day_date(day):
    return date.fromordinal(_EPOCH_ORDINAL + day)


def day_name(day):
    return day_date(day).isoformat()


def day_from_name(name):
    return date.fromisoformat(name).toordinal() - _EPOCH_ORDINAL


# ---------------------------------------------------------------- 常客基線

def daily_minutes(passes):
    """每個（JST 日，呼號）揀 samples 最多嗰個 pass，回 `{日: {呼號: 中間時刻（分鐘）}}`。"""
    best = {}
    for callsign, first, last, samples in passes:
        # 應答機冇設呼號會發一串「@」：好多架機都係咁，唔係一班機
        if not callsign or not callsign.isalnum():
            continue
        mid = (first + last) / 2 + JST_OFFSET
        key = (int(mid // DAY), callsign)
        prev = best.get(key)
        if prev is None or samples > prev[0]:
            best[key] = (samples, (mid % DAY) / MIN)
    by_day = defaultdict(dict)
    for (day, callsign), (_samples, minute) in best.items():
        by_day[day][callsign] = minute
    return by_day


def circular_median(minutes):
    """一日入面嘅時刻（分鐘）嘅中位數，跨午夜都啱：23:50 同 00:10 嘅中位數係 00:00，唔係正午。

    先搵圓形平均做中心，將每個值攤開去中心 ±12 小時內再取中位數；
    所以結果可以細過 0 或者大過 1440（即係前一日尾／下一日頭）。
    """
    angles = [m * 2 * math.pi / 1440 for m in minutes]
    centre = math.degrees(math.atan2(sum(map(math.sin, angles)), sum(map(math.cos, angles)))) % 360 * 4
    return statistics.median(((m - centre + 720) % 1440) - 720 + centre for m in minutes)


def reference_days(day, bad_days):
    """目標日嘅參考日（最近嘅排先）同「係咪退咗去唔跳壞日」。"""
    candidates = [day - k for k in range(1, REF_LOOKBACK_DAYS + 1)]
    ref = [d for d in candidates if d not in bad_days][:REF_DAYS]
    if len(ref) < REF_MIN_DAYS:
        return candidates[:REF_DAYS], True
    return ref, False


def build_regulars(day, by_day, bad_days):
    """目標日嘅常客表。`ok` 係 False 即係歷史未夠（有資料嘅參考日少過 REF_MIN_DAYS）。"""
    ref, fallback = reference_days(day, bad_days)
    have = sum(1 for d in ref if by_day.get(d))
    num, den = REGULAR_SHARE
    need = -(-len(ref) * num // den)    # 向上取整，用整數計（14 × 10/14 用 float 會變 11）
    minutes = defaultdict(list)
    for d in ref:
        for callsign, minute in by_day.get(d, {}).items():
            minutes[callsign].append(minute)
    regulars = sorted([callsign, round(circular_median(seen), 2), round(len(seen) / len(ref), 4)]
                      for callsign, seen in minutes.items() if len(seen) >= need)
    return {'ok': have >= REF_MIN_DAYS, 'ref_days': len(ref), 'have_days': have, 'need': need,
            'fallback': fallback, 'regulars': regulars}


# ---------------------------------------------------------------- pass 索引

class PassIndex:
    """一批 pass 嘅查詢結構：某呼號幾時見到、某段時間新 pass 數、邊度冇任何 pass 覆蓋。

    回測用同一個（裝晒全部 pass 嘅）索引重播每一刻都啱：`seen_at()` 回嘅係 first_seen，
    用嘅人自己同「而家」比；`gap_max()` 會將結果截到問嗰段時間。
    """

    def __init__(self, passes):
        by_callsign = defaultdict(list)
        spans = []
        for callsign, first, last, _samples in passes:
            spans.append((first, last))
            if callsign:
                by_callsign[callsign].append((last, first))
        self._by_callsign = {}
        for callsign, rows in by_callsign.items():
            rows.sort()
            self._by_callsign[callsign] = ([r[0] for r in rows], [r[1] for r in rows])
        spans.sort()
        self.firsts = [s[0] for s in spans]
        self.gaps = []          # 冇任何 pass 覆蓋嘅時段（頭尾兩端唔計）
        end = None
        for first, last in spans:
            if end is not None and first > end:
                self.gaps.append((end, first))
            end = last if end is None else max(end, last)
        self._gap_ends = [g[1] for g in self.gaps]
        self.start = spans[0][0] if spans else None
        self.end = end

    def seen_at(self, callsign, expected):
        """預期喺 `expected` 飛過嘅呼號實際幾時開始見到；冇就回 None。"""
        entry = self._by_callsign.get(callsign)
        if not entry:
            return None
        lasts, firsts = entry
        i = bisect_left(lasts, expected - SEEN_BEFORE)
        if i < len(lasts) and firsts[i] <= expected + SEEN_AFTER:
            return firsts[i]
        return None

    def count_first(self, after, until):
        """first_seen 落喺 (after, until] 嘅 pass 數。"""
        return bisect_right(self.firsts, until) - bisect_right(self.firsts, after)

    def firsts_between(self, start, end):
        """first_seen 落喺 [start, end) 嘅時間（已排序）。"""
        return self.firsts[bisect_left(self.firsts, start):bisect_left(self.firsts, end)]

    def _uncovered(self, start, end):
        """[start, end] 入面每一段冇 pass 覆蓋嘅長度（秒）。"""
        if self.end is None:
            yield end - start
            return
        if start < self.start:
            yield min(self.start, end) - start
        i = bisect_right(self._gap_ends, start)
        while i < len(self.gaps) and self.gaps[i][0] < end:
            a, b = self.gaps[i]
            yield min(b, end) - max(a, start)
            i += 1
        if end > self.end:
            yield end - max(self.end, start)

    def gap_max(self, start, end):
        """[start, end] 入面最長一段冇任何 pass 覆蓋嘅時間（秒）。"""
        return max(self._uncovered(start, end), default=0)

    def outage_seconds(self, start, end):
        """[start, end] 入面，長過 HOLD_GAP 嘅斷線合共幾耐。"""
        return sum(length for length in self._uncovered(start, end) if length >= HOLD_GAP)


class Expectations:
    """幾日嘅常客預期，按預期時刻排好，連埋實際幾時見到。"""

    def __init__(self, regulars_by_day, index):
        rows = sorted((day_start(day) + minute * MIN, callsign, p)
                      for day, regulars in regulars_by_day.items() for callsign, minute, p in regulars)
        self.times = [r[0] for r in rows]
        self.names = [r[1] for r in rows]
        self.cum = [0.0]
        for row in rows:
            self.cum.append(self.cum[-1] + row[2])
        self.seen = [index.seen_at(callsign, expected) for expected, callsign, _p in rows]


def volume_reference(day, index, bad_days):
    """流量參考：之前幾個星期同一日（跳過壞日同冇資料嘅日子）嘅 first_seen，全部移到今日嘅鐘。

    每個參考日回一個排好嘅 list；連前一個鐘都要（午夜後第一個鐘嘅窗會跨日）。
    """
    refs = []
    for weeks in range(1, VOLUME_WEEKS + 1):
        ref_day = day - 7 * weeks
        if ref_day in bad_days:
            continue
        start = day_start(ref_day)
        if not index.count_first(start, start + DAY):
            continue
        shift = 7 * weeks * DAY
        refs.append([t + shift for t in index.firsts_between(start - HOUR, start + DAY)])
        if len(refs) == VOLUME_REFS:
            break
    return refs


# ---------------------------------------------------------------- 評估

def evaluate(now, expectations, index, volume_refs):
    """喺 `now` 計一次。常客唔夠（三個窗嘅應見數都少過 E_MIN）嗰陣 `score` 係 None。"""
    times, cum, seen = expectations.times, expectations.cum, expectations.seen
    hi = bisect_left(times, now - SLACK)
    window = lo = expected = None
    for window in WINDOWS:
        lo = bisect_left(times, now - SLACK - window)
        expected = cum[hi] - cum[lo]
        if expected >= E_MIN:
            break
    missing = [expectations.names[i] for i in range(lo, hi) if seen[i] is None or seen[i] > now]
    observed = (hi - lo) - len(missing)
    score = min(observed / expected, 1.2) if expected >= E_MIN else None

    passes_60m = index.count_first(now - HOUR, now)
    counts = [bisect_right(ref, now) - bisect_right(ref, now - HOUR) for ref in volume_refs]
    reference = statistics.median(counts) if len(counts) >= VOLUME_MIN_REFS else None
    return {
        'score': score,
        'expected': expected,
        'seen': observed,
        'window': window,
        'volume_ratio': passes_60m / reference if reference else None,
        'passes_60m': passes_60m,
        'passes_60m_ref': reference,
        'gap_max': index.gap_max(now - SLACK - window, now),
        'missing': missing,
    }


def new_state():
    return {'level': 'ok', 'since': None, 'low_since': None, 'watch_since': None, 'ok_since': None,
            'last_tick': None, 'episode_started': None}


_TIMERS = ('low_since', 'watch_since', 'ok_since')


def step_state(prev, result, now):
    """狀態機行一步。回 `(新狀態, 顯示狀態)`。

    `level`（ok / watch / degraded）係會保留嘅狀態；顯示狀態另外有 outage（窗入面有斷線）、
    insufficient（常客唔夠）同 unknown（冇基線），呢三種都係凍結 level：唔轉態，持續時間
    亦唔計入（計時器跟住向後移）。
    """
    state = {**new_state(), **(prev or {})}
    last = state['last_tick']
    state['last_tick'] = now
    if last is None or now - last > TICK_GAP_RESET:
        for key in _TIMERS:
            state[key] = None
        last = now

    frozen = None
    if result is None:
        frozen = 'unknown'
    elif result['gap_max'] >= HOLD_GAP:
        frozen = 'outage'
    elif result['score'] is None:
        frozen = 'insufficient'
    if frozen:
        for key in _TIMERS:
            if state[key] is not None:
                state[key] += now - last
        return state, frozen

    score, ratio = result['score'], result['volume_ratio']

    def held(key, condition):
        """condition 持續咗 SUSTAIN 未；唔成立就清計時器。"""
        state[key] = (state[key] if state[key] is not None else now) if condition else None
        return condition and now - state[key] >= SUSTAIN

    if state['level'] == 'degraded':
        if held('ok_since', score >= EXIT_ABOVE):
            state.update(level='ok', since=now, low_since=None, watch_since=None, ok_since=None,
                         episode_started=None)
        return state, state['level']

    low = score < ENTER_BELOW and (ratio is None or ratio < VOLUME_CONFIRM_BELOW)
    started = state['low_since'] if state['low_since'] is not None else now
    if held('low_since', low):
        state.update(level='degraded', since=now, episode_started=started, watch_since=None, ok_since=None)
    elif state['level'] == 'ok':
        if held('watch_since', score < WATCH_BELOW):
            state.update(level='watch', since=now, ok_since=None)
    elif held('ok_since', score >= EXIT_ABOVE):
        state.update(level='ok', since=now, watch_since=None, ok_since=None)
    return state, state['level']


# ---------------------------------------------------------------- 每日結算

def close_day(day, degraded_seconds, index):
    """一日完咗之後嘅紀錄；`bad` 係 True 嘅日子之後唔會做常客同流量嘅參考。"""
    start = day_start(day)
    outage = index.outage_seconds(start, start + DAY)
    return {'date': day_name(day), 'degraded_min': round(degraded_seconds / MIN),
            'outage_min': round(outage / MIN), 'bad': degraded_seconds + outage >= BAD_DAY}


def bad_days(day_records):
    return {day_from_name(r['date']) for r in day_records if r.get('bad')}


# ---------------------------------------------------------------- 輸出

def _duration_text(seconds):
    hours, minutes = divmod(int(seconds // MIN), 60)
    return f'{hours} 小時 {minutes} 分' if hours else f'{minutes} 分鐘'


def alert_message(result, state, now):
    """推送內文（healthcheck_alert 會加「ALERT · 」）。"""
    text = (f"接收健康度低：過去 {result['window'] // MIN} 分鐘應見 {result['expected']:.0f} 架常客，"
            f"只見 {result['seen']} 架（{result['score'] * 100:.0f}%）")
    if result['volume_ratio'] is not None:
        text += f"，流量係平時 {result['volume_ratio'] * 100:.0f}%"
    return text + f"，已持續 {_duration_text(now - state['episode_started'])}"


def document(now, result, state, display, baseline_day, previous=None):
    """砌 health.json。`previous` 係上一份（攞返 24 小時走勢同上一個推送內文）。"""
    previous = previous or {}
    history = [p for p in previous.get('history') or [] if p.get('t')]
    cutoff = iso(now - HISTORY_SPAN)
    history = [p for p in history if p['t'] > cutoff]
    score = None if result is None or result['score'] is None else round(result['score'], 3)
    last = history[-1] if history else None
    if last is None or iso(now - HISTORY_STEP) >= last['t'] or last.get('state') != display:
        history.append({'t': iso(now), 'score': score, 'state': display})

    active = state['level'] == 'degraded'
    alert = {'active': active, 'episode_id': None, 'started_at': None, 'message': None}
    if active:
        alert.update(episode_id=iso(state['episode_started']), started_at=iso(state['episode_started']))
        # 凍結緊（斷線／樣本不足）嗰陣冇新分數，沿用上一個內文
        alert['message'] = (alert_message(result, state, now) if score is not None
                            else (previous.get('alert') or {}).get('message'))

    doc = {
        'model_version': 'health-stat-1',
        'method': 'regulars-seen+volume',
        'baseline_date': day_name(baseline_day),
        'state': display,
        'level': state['level'],
        'since': iso(state['since']),
        'score': score,
        'thresholds': THRESHOLDS,
        'alert': alert,
        'history': history,
    }
    if result is not None:
        ratio, reference = result['volume_ratio'], result['passes_60m_ref']
        doc.update({
            'expected': round(result['expected'], 1),
            'seen': result['seen'],
            'window_min': result['window'] // MIN,
            'slack_min': SLACK // MIN,
            'volume_ratio': None if ratio is None else round(ratio, 3),
            'passes_60m': result['passes_60m'],
            'passes_60m_ref': reference,
            'gap_max_min': round(result['gap_max'] / MIN),
            'low_for_min': 0 if state['low_since'] is None else round((now - state['low_since']) / MIN),
            'missing': result['missing'][:MISSING_MAX],
            'missing_total': len(result['missing']),
        })
    return doc
