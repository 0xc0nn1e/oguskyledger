"""tick：讀 pass → 計 → 寫 `data/ml/`。每樣工作各自 try，一樣失敗唔會拖冧其他。

檔案（全部喺 data/ml/，只有呢個 job 寫）：
- health.json：接收健康度，Django 讀嚟顯示同決定推唔推。
- state.json：狀態機同當日累積。
- baselines.json：尋日同今日嘅常客表、今日嘅流量參考；每日第一個 tick 重建。
- days.jsonl：每日結算（邊日係壞日），只加唔改。第一次行會自己由歷史重播補返。
- health-YYYY-MM.jsonl：每個 tick 一行，影子期用嚟睇「如果開咗推送會幾時響」。
- traffic.json：今日同聽日每個鐘嘅流量預測，今日已過嘅鐘連實際數；Django 讀嚟顯示。
- traffic-base.json：今日同聽日嘅預測本身；每日第一個 tick 重建。
- traffic-log.jsonl：每日一行「預測對實際」，只加唔改。
- winds.json：而家各高度嘅風同急流（飛機回報，尾 6 小時；機少會放大個窗）；Django 讀嚟顯示。
- winds-daily.jsonl：每個 JST 日一行（層數、急流強度同高度），只加唔改。
- pass-forecast.json：符合已啟用 callsign 類 push 規則嘅班次，尾 3 小時至未來 20 小時大約幾時飛過；Django 讀嚟顯示。
- pass-base.json：尋日、今日、聽日全部常客嘅預告同前一程表；每日第一個 tick 重建。
- pass-log.jsonl：每個（日，呼號）一行「預測對實際」，只加唔改。
- dest.json：冇航線班次嘅估計目的地區域（近 28 日，每個 pass 一項）同自我檢查；一個鐘重建一次，Django 讀嚟顯示。
- dest-log.jsonl：每個估計一行（日結嗰陣記），只加唔改；之後個呼號有咗航線就攞嚟對返。
"""

import json
import time
import traceback
from bisect import bisect_right
from pathlib import Path

from forecast import SCHEMA, calendar_jp, dest, health, passes, runtime, traffic, winds
from src import vrs_routes

SEED_DAYS = 60              # 第一次行：重播最近幾多日嚟標壞日
SEED_STEP = 15 * health.MIN
# 重播／建基線之前要有幾多日歷史：常客參考 28 日，流量參考 6 星期
WARMUP_DAYS = max(health.REF_LOOKBACK_DAYS, 7 * health.VOLUME_WEEKS) + 1
MAX_CATCHUP_DAYS = 30       # job 停咗好耐先返嚟：最多補返幾多日嘅每日結算


def fetch_passes(conn, since_day):
    """`pass_date >= since_day`（JST，行 idx_passes_date）嘅 pass。"""
    with conn.cursor() as cur:
        cur.execute("SELECT NULLIF(TRIM(flight), ''), first_seen, last_seen, samples "
                    'FROM aircraft_passes WHERE pass_date >= %s', [health.day_name(since_day)])
        return [(flight, runtime.parse_ts(first), runtime.parse_ts(last), samples)
                for flight, first, last, samples in cur.fetchall()]


def replay(passes, first_day, last_day, step, bad=(), on_tick=None):
    """逐個 tick 重播 first_day 至 last_day，回每日結算。

    壞日係邊行邊標（只用當日之前嘅結算），所以同 job 當時逐日行出嚟嘅一樣。
    """
    index = health.PassIndex(passes)
    by_day = health.daily_minutes(passes)
    bad = set(bad)
    regulars, records, state = {}, [], None
    for day in range(first_day, last_day + 1):
        for d in (day - 1, day):
            if d not in regulars:
                regulars[d] = health.build_regulars(d, by_day, bad)
        regulars.pop(day - 2, None)
        expectations = health.Expectations({d: regulars[d]['regulars'] for d in (day - 1, day)}, index)
        refs = health.volume_reference(day, index, bad)
        degraded = 0
        start = health.day_start(day)
        for now in range(start, start + health.DAY, step):
            result = health.evaluate(now, expectations, index, refs) if regulars[day]['ok'] else None
            last = state['last_tick'] if state else None
            state, display = health.step_state(state, result, now)
            if state['level'] == 'degraded' and last is not None:
                degraded += min(now - last, health.TICK_GAP_RESET)
            if on_tick:
                on_tick(now, result, state, display)
        record = health.close_day(day, degraded, index)
        records.append(record)
        if record['bad']:
            bad.add(day)
    return records


def _baselines(conn, ml_dir, today, bad):
    """尋日同今日嘅常客表、今日嘅流量參考；今日嗰份未有就重建（每日一次嘅大查詢）。"""
    path = ml_dir / 'baselines.json'
    doc = runtime.read_json(path) or {}
    days = doc.get('days') or {}
    names = [health.day_name(today - 1), health.day_name(today)]
    if doc.get('schema') == SCHEMA and all(n in days for n in names) and doc.get('volume_day') == names[1]:
        return days, doc['volume_refs']
    passes = fetch_passes(conn, today - WARMUP_DAYS - 1)
    by_day = health.daily_minutes(passes)
    index = health.PassIndex(passes)
    days = {name: days.get(name) or health.build_regulars(day, by_day, bad)
            for name, day in zip(names, (today - 1, today))}
    # 流量參考淨係用嚟數「呢個鐘有幾多個」，化整做秒，個檔細一半
    refs = [[round(t) for t in ref] for ref in health.volume_reference(today, index, bad)]
    runtime.write_json_atomic(path, {'schema': SCHEMA, 'built_at': runtime.iso(time.time()),
                                     'days': days, 'volume_day': names[1], 'volume_refs': refs})
    runtime.log('baselines_built', day=names[1], regulars=len(days[names[1]]['regulars']),
                ref_days=days[names[1]]['ref_days'], fallback=days[names[1]]['fallback'],
                volume_refs=len(refs))
    return days, refs


def _settle_days(conn, ml_dir, state, today):
    """補返未結算嘅日子（跨日後第一個 tick；job 停咗幾日就一次過補）。回全部每日結算。"""
    path = ml_dir / 'days.jsonl'
    records = runtime.read_jsonl(path)
    done = {r.get('date') for r in records}
    current = state.get('day')
    if current is None and not records:
        # 第一次行：由歷史重播補返，唔係嘅話頭 28 日冇壞日可以跳
        first = today - SEED_DAYS
        passes = fetch_passes(conn, first - WARMUP_DAYS - 1)
        seeded = replay(passes, first, today - 1, SEED_STEP)
        for record in seeded:
            runtime.append_jsonl(path, {**record, 'seeded': True})
        runtime.log('days_seeded', days=len(seeded), bad=sum(1 for r in seeded if r['bad']))
        return seeded
    if current is None or current >= today:
        return records
    first = max(current, today - MAX_CATCHUP_DAYS)
    index = health.PassIndex(fetch_passes(conn, first - 1))
    for day in range(first, today):
        if health.day_name(day) in done:
            continue
        record = health.close_day(day, state.get('degraded_s', 0) if day == current else 0, index)
        runtime.append_jsonl(path, record)
        records.append(record)
        runtime.log('day_closed', **record)
    return records


def run_health(conn, now, ml_dir):
    today = health.jday(now)
    saved = runtime.read_json(ml_dir / 'state.json') or {}
    if saved.get('schema') != SCHEMA:
        saved = {}
    bad = health.bad_days(_settle_days(conn, ml_dir, saved, today))
    if saved.get('day') != today:
        saved.update(day=today, degraded_s=0)
    days, refs = _baselines(conn, ml_dir, today, bad)
    baseline = days[health.day_name(today)]

    index = health.PassIndex(fetch_passes(conn, today - 2))
    result = None
    if baseline['ok']:
        expectations = health.Expectations(
            {health.day_from_name(name): entry['regulars'] for name, entry in days.items()}, index)
        result = health.evaluate(now, expectations, index, refs)
    previous = saved.get('health')
    last = previous['last_tick'] if previous else None
    state, display = health.step_state(previous, result, now)
    if state['level'] == 'degraded' and last is not None:
        saved['degraded_s'] += min(now - last, health.TICK_GAP_RESET)

    doc = health.document(now, result, state, display, today, runtime.read_json(ml_dir / 'health.json'))
    doc = {'schema': SCHEMA, 'generated_at': runtime.iso(now), **doc,
           'fallback': baseline['fallback'],
           'fallback_reason': '唔係壞日嘅參考日唔夠，用咗最近 14 日' if baseline['fallback'] else None}
    runtime.write_json_atomic(ml_dir / 'health.json', doc)
    runtime.write_json_atomic(ml_dir / 'state.json', {**saved, 'schema': SCHEMA, 'health': state})
    line = {key: doc.get(key) for key in ('state', 'level', 'score', 'expected', 'seen', 'window_min',
                                          'volume_ratio', 'passes_60m', 'gap_max_min')}
    month = health.day_name(today)[:7]
    runtime.append_jsonl(ml_dir / f'health-{month}.jsonl',
                         {'t': doc['generated_at'], **line, 'would_alert': doc['alert']['active']})
    return {'state': display, 'score': doc['score']}


def _traffic_base(conn, ml_dir, today, settled):
    """今日同聽日嘅預測；今日嗰份未有就重建，順手記低尋日（同之前漏咗嗰啲日子）預測對實際。"""
    path = ml_dir / 'traffic-base.json'
    name = health.day_name(today)
    base = runtime.read_json(path) or {}
    if base.get('schema') == SCHEMA and base.get('day') == name and not base.get('log_pending'):
        return base
    bad = health.bad_days(settled)
    known = {health.day_from_name(r['date']) for r in settled}
    log_path = ml_dir / 'traffic-log.jsonl'
    log = runtime.read_jsonl(log_path)
    logged = {r.get('date') for r in log}
    # 一日要結算咗（知唔知係壞日）先記；佢嘅參考日亦要全部結算過，所以結算紀錄開始後 LOOKBACK_DAYS 日先有得記
    first = max(today - traffic.ACCURACY_DAYS, min(known, default=today) + traffic.LOOKBACK_DAYS)
    todo = [day for day in range(first, today) if day in known and health.day_name(day) not in logged]
    passes = fetch_passes(conn, min([today, *todo]) - traffic.LOOKBACK_DAYS - 1)
    hourly = traffic.hourly_counts(passes)
    dark = traffic.dark_hours(health.PassIndex(passes).gaps)
    for day in todo:
        record = traffic.log_record(day, hourly, bad, traffic.day_type, dark)
        if day < today - 1:
            record['seeded'] = True     # 事後補計，唔係當日喺網站出過嗰個（計法一樣，數字理應相同）
        runtime.append_jsonl(log_path, record)
        log.append(record)
    base = {'schema': SCHEMA, 'day': name, 'built_at': runtime.iso(time.time()),
            'holiday_calendar': calendar_jp.is_holiday(health.day_date(today)) is not None,
            'today': traffic.day_forecast(today, hourly, bad, traffic.day_type, dark),
            'tomorrow': traffic.day_forecast(today + 1, hourly, bad, traffic.day_type, dark),
            'accuracy': traffic.accuracy(log, today),
            # 尋日未結算（health 今轉失敗）：下一轉再試，唔好漏咗尋日嗰行
            'log_pending': bool(known) and today - 1 not in known}
    runtime.write_json_atomic(path, base)
    runtime.log('traffic_built', day=name, logged=len(todo), refs_today=len(base['today']['refs']),
                refs_tomorrow=len(base['tomorrow']['refs']), accuracy=base['accuracy'])
    return base


def run_traffic(conn, now, ml_dir):
    today = health.jday(now)
    base = _traffic_base(conn, ml_dir, today, runtime.read_jsonl(ml_dir / 'days.jsonl'))
    # 連尋日一齊讀：跨午夜嘅斷線先睇得出。`--now` 試舊資料嗰陣，之後先開始嘅 pass 唔計
    passes = [p for p in fetch_passes(conn, today - 1) if p[1] <= now]
    counts = traffic.hourly_counts(passes).get(today) or [0] * 24
    index = health.PassIndex(passes)
    gaps = list(index.gaps)
    if index.end is not None and now - index.end >= health.HOLD_GAP:
        gaps.append((index.end, now))       # 仲未完嘅斷線
    dark = traffic.dark_hours(gaps).get(today, ())
    now_hour = int((now + health.JST_OFFSET) % health.DAY // health.HOUR)
    hours = []
    for hour in base['today']['hours']:
        entry = dict(hour)
        if hour['h'] <= now_hour:
            entry['actual'] = counts[hour['h']]
            if hour['h'] in dark:
                entry['dark'] = True
        hours.append(entry)
    runtime.write_json_atomic(ml_dir / 'traffic.json', {
        'schema': SCHEMA, 'generated_at': runtime.iso(now), 'model_version': traffic.MODEL_VERSION,
        'method': traffic.METHOD, 'fallback': False, 'fallback_reason': None,
        'holiday_calendar': base['holiday_calendar'], 'now_hour': now_hour,
        'today': {**base['today'], 'hours': hours}, 'tomorrow': base['tomorrow'],
        'accuracy': base['accuracy']})
    return {'today': sum(counts)}


def fetch_winds(conn, start, end):
    """`seen_at` 喺 [start, end) 嘅風觀測（已過品質篩選）。raw_json 喺呢邊 parse：比叫 MySQL 逐欄抽快。"""
    with conn.cursor() as cur:
        cur.execute('SELECT seen_at, icao, alt_baro, raw_json FROM sightings_raw '
                    'WHERE seen_at >= %s AND seen_at < %s', [runtime.seen_bound(start), runtime.seen_bound(end)])
        rows = cur.fetchall()
    observations = []
    for seen_at, icao, alt_baro, raw in rows:
        try:
            raw = json.loads(raw)
        except (TypeError, ValueError):
            continue
        obs = winds.observation(runtime.parse_ts(seen_at), icao, alt_baro, raw)
        if obs:
            observations.append(obs)
    return observations


def _winds_daily(conn, ml_dir, today):
    """每日急流紀錄：補返未記嘅日子（跨日後第一個 tick 記尋日；第一次行補 DAILY_DAYS 日）。回最近嗰批。"""
    path = ml_dir / 'winds-daily.jsonl'
    records = {r.get('date'): r for r in runtime.read_jsonl(path)}
    added = 0
    for day in range(today - winds.DAILY_DAYS, today):
        if health.day_name(day) in records:
            continue
        start = health.day_start(day)
        record = winds.daily_record(day, fetch_winds(conn, start, start + health.DAY))
        runtime.append_jsonl(path, record)
        records[record['date']] = record
        added += 1
    if added:
        runtime.log('winds_daily', days=added)
    names = [health.day_name(day) for day in range(today - winds.DAILY_DAYS, today)]
    return [records[name] for name in names if name in records]


def run_winds(conn, now, ml_dir):
    daily = _winds_daily(conn, ml_dir, health.jday(now))
    span = winds.WINDOWS_H[-1] * health.HOUR
    result = winds.current(fetch_winds(conn, now - span, now), now)
    runtime.write_json_atomic(ml_dir / 'winds.json', {
        'schema': SCHEMA, 'generated_at': runtime.iso(now), 'model_version': winds.MODEL_VERSION,
        'method': winds.METHOD, 'fallback': False, 'fallback_reason': None,
        'window': {'from': runtime.iso(now - result['window_h'] * health.HOUR), 'to': runtime.iso(now),
                   'hours': result['window_h']},
        'latest': runtime.iso(result['latest']), 'stale': result['stale'], 'quality': result['quality'],
        'n_obs': result['n_obs'], 'n_aircraft': result['n_aircraft'],
        'band_ft': winds.BAND_FT, 'jet_floor_ft': winds.JET_FLOOR_FT,
        'bands': result['bands'], 'jet': result['jet'],
        'daily': [{key: record.get(key) for key in ('date', 'jet_kt', 'jet_alt_ft', 'n_obs')} for record in daily]})
    return {'bands': len(result['bands']), 'window_h': result['window_h'],
            'jet_kt': (result['jet'] or {}).get('speed_kt')}


PASS_KEYS = ('eta', 'half_min', 'p', 'n_obs', 'cross_season')     # pass-base.json 入面每個預告嘅欄位次序


def fetch_legs(conn, since_day):
    """同 `fetch_passes()`，多一欄 icao：飛過預告要知邊架機飛邊班。"""
    with conn.cursor() as cur:
        cur.execute("SELECT NULLIF(TRIM(flight), ''), first_seen, last_seen, samples, icao "
                    'FROM aircraft_passes WHERE pass_date >= %s', [health.day_name(since_day)])
        return [(flight, runtime.parse_ts(first), runtime.parse_ts(last), samples, icao)
                for flight, first, last, samples, icao in cur.fetchall()]


def fetch_callsign_rules(conn):
    """已啟用、callsign 類嘅 push 規則：`[(label, [前綴…])]`。淨係讀，唔用 `src/push_rules.py`（佢會建表）。"""
    with conn.cursor() as cur:
        cur.execute('SELECT label, callsign_prefixes FROM push_rules '
                    "WHERE enabled = 1 AND match_type = 'callsign' ORDER BY id")
        rules = [(label, [value.strip().upper() for value in (values or '').split(',') if value.strip()])
                 for label, values in cur.fetchall()]
    return [rule for rule in rules if rule[1]]


def fetch_routes(conn, callsigns):
    """`{呼號: (出發地, 目的地)}`，由 VRS 班次表（`callsign_routes`）攞；冇登記嘅呼號就冇。"""
    if not callsigns:
        return {}
    with conn.cursor() as cur:
        cur.execute('SELECT callsign, from_airport, to_airport FROM callsign_routes '
                    f"WHERE callsign IN ({', '.join(['%s'] * len(callsigns))})", sorted(callsigns))
        return {callsign: (origin, dest) for callsign, origin, dest in cur.fetchall()}


def _season_day(day):
    """`day` 所屬班期季第一日嘅 JST 日序數。"""
    return health.day_from_name(calendar_jp.season_start(health.day_date(day)).isoformat())


def _pass_base(conn, ml_dir, today, settled, rules):
    """尋日、今日、聽日全部常客嘅預告同前一程表；今日嗰份未有就重建，順手記低預測對實際。

    預測對實際記到前日為止：尋日夜晚嘅班次可能仲未飛完（遲 3 小時內都算有出現）。
    第一次行會補返近 ACCURACY_DAYS 日（預告只用當日之前嘅資料，事後計同當日計一樣）。
    """
    path = ml_dir / 'pass-base.json'
    name = health.day_name(today)
    base = runtime.read_json(path) or {}
    if base.get('schema') == SCHEMA and base.get('day') == name:
        return base
    bad = health.bad_days(settled)
    log_path = ml_dir / 'pass-log.jsonl'
    log = runtime.read_jsonl(log_path)
    done = max([str(base.get('logged_through') or ''), *(str(r.get('date') or '') for r in log)])
    try:
        first = max(health.day_from_name(done) + 1, today - passes.ACCURACY_DAYS)
    except ValueError:
        first = today - passes.ACCURACY_DAYS
    todo = range(first, today - 1)
    legs = fetch_legs(conn, min([today - 1, *todo]) - passes.LOOKBACK_DAYS - 2)
    by_day = passes.daily_legs(legs)
    index = passes.index_passes(legs)
    gaps = health.PassIndex([leg[:4] for leg in legs]).gaps
    estimates = {}

    def day_estimates(day):
        if day not in estimates:
            estimates[day] = passes.build_day(day, by_day, _season_day(day), bad)
        return estimates[day]

    for day in (todo if rules else ()):     # 冇規則就冇班次要記
        links = passes.build_links(day, by_day)
        for callsign, est in day_estimates(day).items():
            if not passes.match_rule(callsign, rules):
                continue
            eta, feeder = passes.adjust(callsign, est, links, [day_estimates(day - 1), estimates[day]], index)
            dark = day in bad or passes.is_dark(eta, est['half_min'], gaps)
            record = passes.log_record(day, callsign, est, eta, feeder, index, dark)
            record.update(eta=runtime.iso(record['eta']), actual=runtime.iso(record['actual']))
            if day < today - 2:
                record['seeded'] = True     # 事後補計，唔係當日喺網站出過嗰個（計法一樣，數字理應相同）
            runtime.append_jsonl(log_path, record)
            log.append(record)
    days = {day: day_estimates(day) for day in (today - 1, today)}
    # 聽日嗰份係暫定：今日未過完，唔計入出現率；聽日第一個 tick 會用齊今日嘅資料再計
    days[today + 1] = passes.build_day(today + 1, by_day, _season_day(today + 1), bad | {today})
    listed = {r['callsign'] for r in log if passes.match_rule(str(r.get('callsign') or ''), rules)}
    base = {'schema': SCHEMA, 'day': name, 'built_at': runtime.iso(time.time()),
            'season_start': calendar_jp.season_start(health.day_date(today)).isoformat(),
            'days': {health.day_name(day): {callsign: [est[key] for key in PASS_KEYS]
                                            for callsign, est in found.items()}
                     for day, found in days.items()},
            'links': passes.build_links(today, by_day),
            'accuracy': passes.accuracy(log, today, listed),
            'logged_through': max(done, health.day_name(today - 2))}
    runtime.write_json_atomic(path, base)
    runtime.log('passes_built', day=name, regulars=len(days[today]), links=len(base['links']),
                logged_days=len(todo), accuracy=base['accuracy'] and {
                    key: base['accuracy'][key] for key in ('n', 'mae_min', 'within_band', 'no_show')})
    return base


def run_passes(conn, now, ml_dir):
    today = health.jday(now)
    rules = fetch_callsign_rules(conn)
    base = _pass_base(conn, ml_dir, today, runtime.read_jsonl(ml_dir / 'days.jsonl'), rules)
    estimates = [{callsign: dict(zip(PASS_KEYS, values)) for callsign, values in base['days'][name].items()}
                 for name in sorted(base['days'])]
    # `--now` 試舊資料嗰陣，之後先開始嘅 pass 唔計，飛緊嗰個截到「而家」
    legs = [(callsign, first, min(last, now), samples, icao)
            for callsign, first, last, samples, icao in fetch_legs(conn, today - 2) if first <= now]
    index = passes.index_passes(legs)
    span = health.PassIndex([leg[:4] for leg in legs])
    gaps = list(span.gaps)
    if span.end is not None and now - span.end >= health.HOLD_GAP:
        gaps.append((span.end, now))        # 仲未完嘅斷線
    items = []
    upcoming = 0
    for found in estimates:
        for callsign, est in found.items():
            upcoming += now < est['eta'] <= now + passes.NEXT_HOURS * health.HOUR
            label = passes.match_rule(callsign, rules)
            if not label:
                continue
            eta, feeder = passes.adjust(callsign, est, base['links'], estimates, index)
            if not now - passes.RECENT <= eta <= now + passes.HORIZON:
                continue
            state, seen_at = passes.status(eta, est['half_min'], callsign, index, now)
            half = est['half_min'] * health.MIN
            items.append({
                'callsign': callsign, 'rule_label': label, 'eta': runtime.iso(eta),
                'eta_lo': runtime.iso(eta - half), 'eta_hi': runtime.iso(eta + half),
                'half_width_min': est['half_min'], 'p': est['p'], 'n_obs': est['n_obs'],
                'cross_season': est['cross_season'], 'adjusted': feeder is not None,
                'feeder': feeder and {'callsign': feeder['callsign'], 'dev_min': feeder['dev_min']},
                'icao_expected': feeder and feeder['icao'],
                'status': state, 'seen_at': runtime.iso(seen_at),
                # 未見而預計範圍撞正斷線：唔係班機遲，係收唔到
                'dark': state != 'seen' and passes.is_dark(eta, est['half_min'], gaps)})
    items.sort(key=lambda item: (item['eta'], item['callsign']))
    routes = fetch_routes(conn, {item['callsign'] for item in items})
    for item in items:
        item['from'], item['to'] = routes.get(item['callsign'], (None, None))
    runtime.write_json_atomic(ml_dir / 'pass-forecast.json', {
        'schema': SCHEMA, 'generated_at': runtime.iso(now), 'model_version': passes.MODEL_VERSION,
        'method': passes.METHOD, 'fallback': False, 'fallback_reason': None,
        'season_start': base['season_start'],
        'recent_h': passes.RECENT // health.HOUR, 'horizon_h': passes.HORIZON // health.HOUR,
        'next_hours': passes.NEXT_HOURS, 'regulars_next': upcoming,
        'rules': [label for label, _prefixes in rules],
        'items': items, 'accuracy_28d': base['accuracy']})
    return {'items': len(items), 'regulars_next': upcoming}


def fetch_dest_passes(conn, since_day, now):
    """估目的地用嘅 pass：有航班式呼號、已經完結（最後一次見到係 `dest.SETTLE` 之前）嘅。

    回 `[(key, pass_date, 呼號, 有冇目的地, icao, 開始, 結束)]`；key 係 `icao|first_seen`
    （first_seen 用 DB 原字串，Django 嗰邊照樣砌返嚟查）。
    """
    with conn.cursor() as cur:
        cur.execute("SELECT icao, first_seen, last_seen, pass_date, NULLIF(TRIM(flight), ''), "
                    "COALESCE(TRIM(to_airport), '') <> '' FROM aircraft_passes WHERE pass_date >= %s",
                    [health.day_name(since_day)])
        rows = cur.fetchall()
    found = []
    for icao, first, last, pass_date, flight, routed in rows:
        end = runtime.parse_ts(last)
        if dest.is_flight(flight) and end + dest.SETTLE <= now:
            found.append((f'{icao}|{first}', pass_date, flight, bool(routed), icao, runtime.parse_ts(first), end))
    return found


def fetch_positions(conn, start, end):
    """`seen_at` 喺 [start, end) 有位置嘅 raw：`[(ts, icao, lat, lon, alt_baro, track)]`。"""
    with conn.cursor() as cur:
        cur.execute('SELECT seen_at, icao, lat, lon, alt_baro, track FROM sightings_raw '
                    'WHERE seen_at >= %s AND seen_at < %s AND lat IS NOT NULL AND lon IS NOT NULL',
                    [runtime.seen_bound(start), runtime.seen_bound(end)])
        return [(runtime.parse_ts(seen_at), icao, lat, lon, alt, track)
                for seen_at, icao, lat, lon, alt, track in cur.fetchall()]


def fetch_near_routes(conn):
    """`callsign_routes`（網站信嘅航線）：`{正規化呼號: 機場碼 list}`。"""
    with conn.cursor() as cur:
        cur.execute('SELECT callsign, airport_codes FROM callsign_routes')
        return {callsign: codes.split('-') for callsign, codes in cur.fetchall() if codes}


def _dest_points(conn, found, start, now):
    """逐日讀位置，分返落每個 pass（同一架機按時間對）。回 `{pass 序號: [(ts, lat, lon, alt, track)]}`。"""
    spans = {}
    for n, row in enumerate(found):
        spans.setdefault(row[4], []).append((row[5], row[6], n))
    for rows in spans.values():
        rows.sort()
    points = {}
    while start < now:
        end = start + health.DAY
        for ts, icao, lat, lon, alt, track in fetch_positions(conn, start, end):
            rows = spans.get(icao)
            if not rows:
                continue
            at = bisect_right(rows, (ts, float('inf'), 0)) - 1
            if at >= 0 and ts <= rows[at][1]:
                points.setdefault(rows[at][2], []).append((ts, lat, lon, alt, track))
        start = end
    return points


def _dest_log(ml_dir, doc, today, found, estimates):
    """日結：將未記嘅日子（到尋日為止）嘅估計寫入 dest-log.jsonl。回 `(之前已有嘅紀錄, 記到邊日, 新加幾多行)`。

    回嘅紀錄唔包今次新加嗰啲：啱啱先估嘅呼號一定未有航線，事後對返（`dest.late_score`）用唔著。
    """
    path = ml_dir / 'dest-log.jsonl'
    log = runtime.read_jsonl(path)
    done = max([str(doc.get('logged_through') or ''), *(str(r.get('date') or '') for r in log)])
    yesterday = health.day_name(today - 1)
    added = 0
    for key, pass_date, *_rest in sorted(found, key=lambda row: (row[1], row[0])):
        if not done < pass_date <= yesterday or key not in estimates:
            continue
        label, source, callsign = estimates[key]
        record = {'date': pass_date, 'key': key, 'callsign': callsign, 'region': label, 'source': source}
        if pass_date < yesterday:
            record['seeded'] = True     # 事後補記（第一次行，或者 job 停過）：用嘅係今日嘅表同今日嘅 VRS 資料
        runtime.append_jsonl(path, record)
        added += 1
    return log, max(done, yesterday), added


def run_dest(conn, now, ml_dir):
    path = ml_dir / 'dest.json'
    hour = int(now // health.HOUR)
    doc = runtime.read_json(path) or {}
    if doc.get('schema') == SCHEMA and doc.get('built_hour') == hour:
        return {'estimated': doc.get('estimated')}      # 一個鐘重建一次就夠
    rx = runtime.receiver()
    airports = vrs_routes.load_airports(runtime.VRS_DIR) if rx else {}
    if not airports:
        # 唔係故障：未設接收機位置，或者未 clone VRS 資料（`manage.py import_vrs_routes`）。冇檔，網站自然收埋
        return {'skipped': '未有 VRS 資料' if rx else '未設接收機位置'}
    today = health.jday(now - dest.LOG_DELAY)       # 「今日」遲少少先轉：等午夜前後嘅 pass 完結咗先日結
    name = health.day_name(today)
    since = today - dest.WINDOW_DAYS
    found = fetch_dest_passes(conn, since, now)
    near = fetch_near_routes(conn)
    wanted = {vrs_routes.normalise_callsign(row[2]) for row in found if not row[3]} - set(near) - {None}
    points = _dest_points(conn, found, health.day_start(since), now)
    estimates, summary = dest.analyse(
        [(row[0], row[2], row[3], points.get(n, ())) for n, row in enumerate(found)],
        near, vrs_routes.load_routes(runtime.VRS_DIR, only=wanted), airports, rx)

    late, logged_through, added = doc.get('late'), doc.get('logged_through'), 0
    if doc.get('schema') != SCHEMA or doc.get('day') != name:
        log, logged_through, added = _dest_log(ml_dir, doc if doc.get('schema') == SCHEMA else {},
                                               today, found, estimates)
        late = {**dest.late_score(log, near, airports, rx, health.day_name(today - dest.LATE_DAYS)),
                'days': dest.LATE_DAYS}
    route_ok = summary['route_check']['ok']
    runtime.write_json_atomic(path, {
        'schema': SCHEMA, 'generated_at': runtime.iso(now), 'model_version': dest.MODEL_VERSION,
        'method': dest.METHOD, 'fallback': not route_ok,
        'fallback_reason': None if route_ok else 'VRS 遠航線自我檢查唔過關，淨係用航跡查表',
        'built_hour': hour, 'day': name, 'logged_through': logged_through,
        'window_days': dest.WINDOW_DAYS, **summary, 'late': late,
        'estimates': {key: [label, source] for key, (label, source, _callsign) in sorted(estimates.items())}})
    runtime.log('dest_built', day=name, targets=summary['targets'], **summary['by_source'],
                route_check=summary['route_check'], track_cells=summary['track_check']['cells'],
                logged=added, late=late)
    return {'estimated': summary['estimated']}


TASKS = (('health', run_health), ('traffic', run_traffic), ('winds', run_winds), ('passes', run_passes),
         ('dest', run_dest))


def run_tick(now=None, ml_dir=None, only=None):
    """跑一次。回有幾多樣工作失敗（0 即係全部得）。"""
    now = time.time() if now is None else now
    ml_dir = Path(ml_dir or runtime.ML_DIR)
    failed = 0
    started = time.monotonic()
    with runtime.single_instance(ml_dir) as acquired:
        if not acquired:
            runtime.log('tick_skipped', reason='另一個 tick 行緊')
            return 0
        try:
            conn = runtime.connect_ro()
        except Exception as e:
            # DB 連唔到：乜都唔寫，舊檔自然過期，Django 當冇資料
            runtime.log('tick_failed', error=f'{type(e).__name__}: {e}'[:200])
            return 1
        summary = {}
        try:
            for name, task in TASKS:
                if only and name not in only:
                    continue
                try:
                    summary[name] = task(conn, now, ml_dir)
                except Exception as e:
                    failed += 1
                    runtime.log('task_failed', task=name, error=f'{type(e).__name__}: {e}'[:200],
                                traceback=traceback.format_exc()[-1500:])
        finally:
            conn.close()
    runtime.log('tick', seconds=round(time.monotonic() - started, 2), failed=failed, **summary)
    return failed
