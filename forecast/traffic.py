"""每小時流量預測：之前幾個星期同一類日子、同一個鐘嘅中位數。純統計。

離線試過 gradient boosting（`analysis/reception.py`）：每個鐘只係準多大約一架次，柱狀圖上面
睇唔出；反而「參考日跳過壞日」呢個簡單處理影響大得多。所以淨係出統計版。

一日嘅預測淨係用嗰日之前兩日或者更早嘅資料（前一晚出嗰陣，尋日先係最新一個完整日），
所以同一日嘅預測幾時計都一樣：事後對數用嘅就係當時網站顯示嗰個。
"""

import statistics

from forecast import calendar_jp, health

MODEL_VERSION = 'traffic-stat-1'
METHOD = 'median4w-skip-bad'
LOOKBACK_DAYS = 42      # 最多睇返幾多日搵參考日
REFS = 4                # 用最近幾多個
MIN_REFS = 2            # 少過呢個數就唔出預測
BAND_WIDEN_PCT = 10     # 範圍＝參考值最細至最大，兩邊各放闊一成（用整數計，唔好俾浮點尾數搞到多咗 1）
# 一個鐘入面有咁耐係斷線（長過 health.HOLD_GAP 嘅空白），嗰個鐘嘅數就唔係流量：唔做參考、唔計分
DARK_MIN = 30 * health.MIN
ACCURACY_DAYS = 28      # 準確度睇返幾多日


def day_type(day, is_holiday=calendar_jp.is_holiday):
    """日子類別：0–6＝星期一至日；日本公眾假期當星期日。"""
    moment = health.day_date(day)
    return 6 if is_holiday(moment) else moment.weekday()


def hourly_counts(passes):
    """`{JST 日: [24 個鐘嘅新 pass 數]}`，按 first_seen 計。"""
    counts = {}
    for _callsign, first, _last, _samples in passes:
        local = first + health.JST_OFFSET
        row = counts.setdefault(int(local // health.DAY), [0] * 24)
        row[int(local % health.DAY // health.HOUR)] += 1
    return counts


def dark_hours(gaps):
    """`{JST 日: {鐘}}`：俾斷線遮咗起碼 DARK_MIN 嘅鐘。`gaps` 係冇任何 pass 覆蓋嘅 (開始, 完) 時段。"""
    dark = {}
    for start, end in gaps:
        if end - start < health.HOLD_GAP:
            continue
        hour = start - start % health.HOUR      # JST 同 UTC 差成個鐘，整點係同一刻
        while hour < end:
            if min(end, hour + health.HOUR) - max(start, hour) >= DARK_MIN:
                local = hour + health.JST_OFFSET
                dark.setdefault(int(local // health.DAY), set()).add(int(local % health.DAY // health.HOUR))
            hour += health.HOUR
    return dark


def reference_days(target, hourly, bad_days, kind):
    """`target` 嘅參考日（最近嘅排先）：同一類日子、有資料、唔係壞日，而且起碼早兩日。"""
    wanted = kind(target)
    refs = []
    for day in range(target - 2, target - LOOKBACK_DAYS - 1, -1):
        if day in hourly and day not in bad_days and kind(day) == wanted:
            refs.append(day)
            if len(refs) == REFS:
                break
    return refs


def forecast_day(target, hourly, bad_days, kind, dark=None):
    """`target` 嗰日 24 個鐘嘅預測同參考日：`([{'h', 'forecast', 'lo', 'hi'}], [參考日])`。

    某個鐘嘅參考值（唔計斷線嗰啲）少過 MIN_REFS 個，嗰個鐘就冇預測（None）。
    """
    dark = dark or {}
    refs = reference_days(target, hourly, bad_days, kind)
    hours = []
    for h in range(24):
        values = [hourly[day][h] for day in refs if h not in dark.get(day, ())]
        if len(values) < MIN_REFS:
            hours.append({'h': h, 'forecast': None, 'lo': None, 'hi': None})
            continue
        hours.append({'h': h, 'forecast': round(statistics.median(values)),
                      'lo': min(values) * (100 - BAND_WIDEN_PCT) // 100,
                      'hi': -(-max(values) * (100 + BAND_WIDEN_PCT) // 100)})
    return hours, refs


def day_forecast(target, hourly, bad_days, kind, dark=None):
    """輸出檔入面一日嘅預測。"""
    hours, refs = forecast_day(target, hourly, bad_days, kind, dark)
    return {'date': health.day_name(target), 'day_type': kind(target),
            'refs': [health.day_name(day) for day in refs], 'hours': hours}


def score(hours, actual, dark=()):
    """預測對實際：`(絕對誤差總和, 實際總和, 落喺範圍入面嘅鐘數, 計咗幾多個鐘)`。冇預測、斷線嘅鐘唔計。"""
    err = total = inside = n = 0
    for hour, real in zip(hours, actual):
        if hour['forecast'] is None or hour['h'] in dark:
            continue
        n += 1
        err += abs(real - hour['forecast'])
        total += real
        inside += hour['lo'] <= real <= hour['hi']
    return err, total, inside, n


def log_record(target, hourly, bad_days, kind, dark=None):
    """一日完咗之後嘅「預測對實際」紀錄（traffic-log.jsonl 嘅一行）。"""
    dark = dark or {}
    hours, refs = forecast_day(target, hourly, bad_days, kind, dark)
    actual = hourly.get(target) or [0] * 24
    err, total, inside, n = score(hours, actual, dark.get(target, ()))
    return {'date': health.day_name(target), 'day_type': kind(target), 'bad': target in bad_days,
            'refs': len(refs), 'forecast': [hour['forecast'] for hour in hours],
            'lo': [hour['lo'] for hour in hours], 'hi': [hour['hi'] for hour in hours],
            'actual': actual, 'dark': sorted(dark.get(target, ())),
            'abs_err': err, 'actual_total': total, 'inside': inside, 'hours': n}


def accuracy(log, today):
    """近 ACCURACY_DAYS 日嘅準確度（壞日同冇預測嘅日子唔計）；冇得計回 None。"""
    rows = {}
    for record in log:
        day = health.day_from_name(record['date'])
        if today - ACCURACY_DAYS <= day < today and not record.get('bad') and record.get('hours'):
            rows[day] = record
    err = sum(r['abs_err'] for r in rows.values())
    total = sum(r['actual_total'] for r in rows.values())
    n = sum(r['hours'] for r in rows.values())
    if not n or not total:
        return None
    return {'wape': round(err / total * 100, 1), 'mae': round(err / n, 1),
            'within_band': round(sum(r['inside'] for r in rows.values()) / n, 3), 'n_days': len(rows)}
