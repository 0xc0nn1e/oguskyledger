"""回測：用歷史 pass 逐個 tick 重播健康度規則，睇佢會幾時響。只讀、乜都唔寫。

    python -m forecast backtest --from YYYY-MM-DD --to YYYY-MM-DD [--step 5]
"""

from collections import Counter
from datetime import datetime, timedelta, timezone

from forecast import health, tasks

JST = timezone(timedelta(hours=9))
OLD_RULE_GAP = 60 * health.MIN      # healthcheck_alert 嘅 THRESHOLD_MIN


def _clock(ts):
    return datetime.fromtimestamp(ts, JST).strftime('%m-%d %H:%M')


def run(passes, first_day, last_day, step):
    """回 `{'days': 每日結算, 'episodes': 每次 degraded, 'states': 顯示狀態嘅 tick 數, 'outages': 舊規則會響嘅斷線}`。"""
    episodes, states = [], Counter()
    open_episode = {}

    def on_tick(now, result, state, display):
        states[display] += 1
        if state['level'] == 'degraded':
            if not open_episode:
                open_episode.update(start=now, low_since=state['episode_started'], min_score=None,
                                    min_volume=None)
            open_episode['end'] = now
            if result is not None and result['score'] is not None:
                for key, value in (('min_score', result['score']), ('min_volume', result['volume_ratio'])):
                    if value is not None and (open_episode[key] is None or value < open_episode[key]):
                        open_episode[key] = value
        elif open_episode:
            episodes.append(dict(open_episode))
            open_episode.clear()

    days = tasks.replay(passes, first_day, last_day, step, on_tick=on_tick)
    if open_episode:
        episodes.append(dict(open_episode))
    index = health.PassIndex(passes)
    lo, hi = health.day_start(first_day), health.day_start(last_day + 1)
    outages = [(a, b) for a, b in index.gaps if b - a >= OLD_RULE_GAP and a < hi and b > lo]
    return {'days': days, 'episodes': episodes, 'states': dict(states), 'outages': outages}


def report(result, step):
    """回測結果嘅文字摘要（一行一個 list item）。"""
    days, episodes = result['days'], result['episodes']
    ticks = sum(result['states'].values()) or 1
    lines = [f"重播 {days[0]['date']} 至 {days[-1]['date']}（{len(days)} 日，每 {step // health.MIN} 分鐘一次）",
             '顯示狀態佔比：' + '、'.join(f'{name} {count / ticks:.1%}'
                                          for name, count in sorted(result['states'].items())),
             f'健康度警報 {len(episodes)} 次：']
    for ep in episodes:
        score = '—' if ep['min_score'] is None else f"{ep['min_score']:.2f}"
        volume = '—' if ep['min_volume'] is None else f"{ep['min_volume']:.2f}"
        lines.append(f"  {_clock(ep['start'])} 至 {_clock(ep['end'])}（由 {_clock(ep['low_since'])} 開始低）"
                     f' 最低分 {score} 最低流量比 {volume}')
    bad = [d for d in days if d['bad']]
    lines.append(f'壞日 {len(bad)} 日：' + '、'.join(
        f"{d['date'][5:]}（差 {d['degraded_min']}／斷 {d['outage_min']} 分）" for d in bad))
    lines.append(f"舊規則（60 分鐘冇 pass）會響 {len(result['outages'])} 次：" + '、'.join(
        f'{_clock(a)}（{(b - a) // health.MIN:.0f} 分）' for a, b in result['outages']))
    return lines
