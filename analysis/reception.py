"""方向 4：接收效能監察 + 每小時流量預測。

A. 健康指數：每日「應該見到」嘅班次 = 前 14 日出現 >= 10 日嘅 callsign（隨時刻表自動更新）；
   指數 = 今日真係見到嘅比例。收訊正常應該接近 1。
B. raw 佐證（存檔有嘅日子）：每日有數據嘅分鐘數（ingest 有冇行）、定位點距離 p95（收得幾遠）、
   rssi 中位數，用嚟分辨「停機」同「收得差」。
C. 異常偵測：每小時 pass 數 vs 同一 hour-of-week 前 4 週中位數（日本假期當星期日），
   用已知低谷日驗證捉唔捉到、幾時捉到。
D. 流量預測：每小時 pass 數，前一日收市預測翌日 24 小時。rolling-origin 每週重 fit，
   比較 seasonal naive、4 週 profile、HistGradientBoosting。異常日唔入訓練 target 同評分。

輸出 data/analysis/reception_daily.parquet（每日指數 + 異常 flag）俾其他分析重用。
"""

import json

import holidays
import numpy as np
import pandas as pd
from sklearn.ensemble import HistGradientBoostingRegressor

from common import (INK, INK2, JST, KNOWN_LOW_DAYS, MUTED, OUT, SERIES, STATUS, dist_bearing,
                    load_passes, load_raw, note, save_fig, setup_matplotlib, write_json)

TOPIC = 'reception'
CANDLE_WINDOW, CANDLE_MIN = 14, 10
DEGRADED = 0.85          # 健康指數低過呢個當收訊異常
HOUR_RATIO = 0.6         # 每小時實際 / 預期低過呢個當可疑
JP = holidays.Japan(years=[2026, 2027])


def today():
    return pd.Timestamp.now(tz=JST).tz_localize(None).normalize()


def health_index(p):
    cd = p.loc[p['flight'].notna(), ['pass_date', 'flight']].drop_duplicates()
    cd['pass_date'] = pd.to_datetime(cd['pass_date'])
    cd = cd[cd['pass_date'] < today()]   # 今日未完，唔計
    days = pd.date_range(cd['pass_date'].min(), cd['pass_date'].max(), freq='D')
    m = (cd.assign(v=1).pivot_table(index='pass_date', columns='flight', values='v', aggfunc='max')
         .reindex(days).fillna(0).astype(np.int8))
    prior = m.rolling(CANDLE_WINDOW, min_periods=CANDLE_WINDOW).sum().shift(1)
    expected = prior >= CANDLE_MIN
    n_exp = expected.sum(axis=1)
    seen = (m.astype(bool) & expected).sum(axis=1)
    out = pd.DataFrame({'expected': n_exp, 'seen': seen})
    out['index'] = np.where(out['expected'] > 0, out['seen'] / out['expected'].clip(lower=1), np.nan)
    out['passes'] = p.groupby(pd.to_datetime(p['pass_date'])).size().reindex(days).fillna(0)
    return out


def raw_daily():
    raw = load_raw(columns=['seen_at', 'lat', 'lon', 'rssi', 'icao'])
    t = raw['seen_at'].dt.tz_convert(JST)
    raw['date'] = t.dt.tz_localize(None).dt.normalize()
    raw['minute'] = t.dt.floor('min')
    pos = raw.dropna(subset=['lat', 'lon']).copy()
    pos['km'], pos['brg'] = dist_bearing(pos['lat'], pos['lon'])
    pos = pos[pos['km'] < 400]  # 同 query_coverage 一樣剔走爛座標
    g = raw.groupby('date').agg(rows=('icao', 'size'), aircraft=('icao', 'nunique'),
                                minutes=('minute', 'nunique'), rssi_med=('rssi', 'median'))
    g['range_p95_km'] = pos.groupby('date')['km'].quantile(0.95)
    g['range_max_km'] = pos.groupby('date')['km'].max()
    # 第一日同最後一日唔完整（存檔按 UTC 日，呢度按 JST 日）
    return g.iloc[1:-1]


def hourly_counts(p):
    t = p['first_seen'].dt.tz_convert(JST).dt.tz_localize(None).dt.floor('h')
    t = t[t < today()]
    s = t.value_counts().sort_index()
    idx = pd.date_range(s.index.min().normalize(), s.index.max().normalize() + pd.Timedelta(hours=23),
                        freq='h')
    h = s.reindex(idx).fillna(0).rename('n').to_frame()
    h['date'] = h.index.normalize()
    h['hour'] = h.index.hour
    wd = h.index.day_of_week.values.copy()
    wd[np.isin(h.index.date, list(JP.keys()))] = 6   # 假期當星期日
    h['dow'] = wd
    h['holiday'] = np.isin(h.index.date, list(JP.keys())).astype(int)
    return h


def add_expectation(h, bad_days):
    """同一 hour-of-week 前 4 週中位數（異常日嘅值唔用）。"""
    vals = h['n'].where(~h['date'].isin(bad_days))
    lags = np.column_stack([vals.shift(168 * k).values for k in range(1, 5)])
    h['expected'] = np.nanmedian(np.where(np.isnan(lags), np.nan, lags), axis=1)
    return h


def detect(h):
    h['ratio'] = h['n'] / h['expected']
    busy = h['expected'] >= 20
    h['flag'] = (busy & (h['ratio'] < HOUR_RATIO)) | ((h['expected'] >= 5) & (h['n'] == 0))
    day = h.groupby('date').agg(flag_hours=('flag', 'sum'), n=('n', 'sum'), exp=('expected', 'sum'))
    day['day_flag'] = day['flag_hours'] >= 3
    return h, day


def classify(idx, h, rawd):
    """每日原因：停機 / 收得差 / 班表變動 / 正常。

    停機：>= 2 個鐘冇 pass（預期 >= 5）。收得差：唔係停機，但全日 pass < 預期 70%，
    或者 raw 定位距離 p95 < 平時 75%。班表變動：健康指數 < 85% 但 pass 數正常。
    """
    h = h.assign(outage=(h['n'] == 0) & (h['expected'] >= 5))
    g = h.groupby('date').agg(outage_h=('outage', 'sum'), flag_h=('flag', 'sum'),
                              n=('n', 'sum'), exp=('expected', 'sum'))
    d = idx.join(g).join(rawd[['minutes', 'range_p95_km']], how='left')
    d['n_ratio'] = d['n'] / d['exp'].where(d['exp'] > 0)
    d['range_ratio'] = d['range_p95_km'] / rawd['range_p95_km'].median()
    cause = np.full(len(d), 'ok', dtype=object)
    outage = d['outage_h'] >= 2
    degraded = ~outage & ((d['n_ratio'] < 0.7) | (d['range_ratio'] < 0.75))
    schedule = ~outage & ~degraded & (d['index'] < DEGRADED)
    cause[outage.values] = 'outage'
    cause[degraded.values] = 'degraded'
    cause[schedule.values] = 'schedule'
    d['cause'] = cause
    return d


CAUSE_LABEL = {'outage': '停機（有成個鐘冇數）', 'degraded': '收得差（冇停但數量／距離跌）',
               'schedule': '班表變動（pass 數正常）'}


def episodes(dates):
    dates = sorted(pd.to_datetime(dates))
    out, cur = [], [dates[0]]
    for d in dates[1:]:
        if (d - cur[-1]).days == 1:
            cur.append(d)
        else:
            out.append(cur)
            cur = [d]
    out.append(cur)
    return out


def forecast(h, bad_days):
    """前一日收市預測翌日每小時 pass 數，rolling-origin 每週重 fit。"""
    h = h.copy()
    good = ~h['date'].isin(bad_days)
    clean = h['n'].where(good)
    for k in (1, 2, 3, 4):
        h[f'lag{168 * k}'] = clean.shift(168 * k)
    h['lag24'] = clean.shift(24)          # 預測嗰陣尋日已經完
    h['prof4'] = h[[f'lag{168 * k}' for k in (1, 2, 3, 4)]].median(axis=1)
    day_tot = clean.groupby(h['date']).transform('sum').where(good)
    h['prevday_total'] = day_tot.shift(24)
    h['doy'] = h.index.day_of_year
    feats = ['hour', 'dow', 'holiday', 'lag168', 'lag336', 'lag504', 'lag672', 'lag24', 'prof4',
             'prevday_total', 'doy']
    h['snaive'] = h['lag168'].fillna(h['lag336'])

    start = pd.Timestamp('2026-10-05')   # 星期一
    end = h['date'].max()
    preds = []
    while start <= end:
        week = (h['date'] >= start) & (h['date'] < start + pd.Timedelta(days=7))
        train = (h['date'] < start) & good & h['lag672'].notna()
        m = HistGradientBoostingRegressor(loss='poisson', learning_rate=0.05, max_iter=400,
                                          max_leaf_nodes=31, random_state=0)
        m.fit(h.loc[train, feats], h.loc[train, 'n'])
        preds.append(pd.Series(m.predict(h.loc[week, feats]), index=h.index[week]))
        start += pd.Timedelta(days=7)
    h['gbm'] = pd.concat(preds)
    ev = h[(h['date'] >= '2026-10-05') & good & h['snaive'].notna() & h['prof4'].notna()]
    res = {}
    for name, col in [('上週同一個鐘（seasonal naive）', 'snaive'), ('前 4 週同一個鐘中位數', 'prof4'),
                      ('Gradient boosting', 'gbm')]:
        err = (ev[col] - ev['n']).abs()
        res[name] = {'mae': float(err.mean()),
                     'wape': float(err.sum() / ev['n'].sum()),
                     'daily_wape': float((ev.groupby('date')[col].sum() - ev.groupby('date')['n'].sum())
                                         .abs().sum() / ev['n'].sum())}
    # 換季（10-25）前後分開睇
    for label, mask in [('換季前 10-05~10-24', ev['date'] < '2026-10-25'),
                        ('換季後 10-25 起', ev['date'] >= '2026-10-25')]:
        e = ev[mask]
        res[label] = {k: float((e[c] - e['n']).abs().sum() / e['n'].sum())
                      for k, c in [('snaive_wape', 'snaive'), ('prof4_wape', 'prof4'), ('gbm_wape', 'gbm')]}
    return h, ev, res


def charts(idx, rawd, h, day, ev, eps):
    plt = setup_matplotlib()
    paths = []

    # 1. 健康指數
    d = idx.dropna(subset=['index'])
    fig, ax = plt.subplots(figsize=(9, 3.4))
    ax.plot(d.index, d['index'] * 100, color=SERIES[0], linewidth=1.5)
    for cause, color in (('outage', STATUS['critical']), ('degraded', STATUS['serious']),
                         ('schedule', MUTED)):
        sel = d[d['cause'] == cause]
        ax.plot(sel.index, sel['index'] * 100, 'o', color=color, markersize=5,
                markeredgecolor='white', markeredgewidth=1.2, label=CAUSE_LABEL[cause])
    ax.set_ylim(0, 105)
    ax.set_title('接收健康指數：每日「應該見到」嘅規律班次，實際見到幾多 %')
    ax.legend(loc='upper left', fontsize=8.5, ncol=3, bbox_to_anchor=(0, -0.08))
    note(ax, f'應該見到 = 前 {CANDLE_WINDOW} 日出現 ≥{CANDLE_MIN} 日嘅 callsign（每日約 '
             f'{int(d["expected"].median())} 個），隨時刻表換季自動更新。', y=-0.24)
    paths.append(save_fig(fig, TOPIC, '1_health_index', d.reset_index(names='date')))

    # 2. raw 佐證：三個 small multiples（唔用雙軸）
    r = rawd.join(idx[['index', 'cause']], how='left')
    fig, axes = plt.subplots(3, 1, figsize=(9, 6.4), sharex=True)
    specs = [('minutes', '每日有數據嘅分鐘數', 1440), ('range_p95_km', '定位點距離 p95（km）', None),
             ('rssi_med', 'rssi 中位數（dBFS）', None)]
    for ax, (col, title, top) in zip(axes, specs):
        ax.plot(r.index, r[col], color=SERIES[0], linewidth=1.5)
        for cause, color in (('outage', STATUS['critical']), ('degraded', STATUS['serious'])):
            sel = r['cause'] == cause
            ax.plot(r.index[sel], r.loc[sel, col], 'o', color=color, markersize=4.5,
                    markeredgecolor='white', markeredgewidth=1, label=CAUSE_LABEL[cause])
        ax.set_title(title, fontsize=10.5)
        if top:
            ax.set_ylim(0, top * 1.05)
    axes[0].legend(loc='lower left', fontsize=8, ncol=2)
    fig.suptitle('raw 佐證：停機定收得差？', x=0.06, ha='left', fontsize=12, fontweight='semibold',
                 color=INK)
    fig.tight_layout()
    paths.append(save_fig(fig, TOPIC, '2_raw_evidence', r.reset_index(names='date')))

    # 3. 偵測時間線：11 月低谷前後
    w = h[(h.index >= '2026-11-04') & (h.index < '2026-11-16')]
    fig, ax = plt.subplots(figsize=(9, 3.4))
    ax.plot(w.index, w['expected'], color=MUTED, linewidth=1.5, label='預期（前 4 週同一個鐘中位數）')
    ax.plot(w.index, w['n'], color=SERIES[0], linewidth=1.5, label='實際')
    f = w[w['flag']]
    ax.plot(f.index, f['n'], 'o', color=STATUS['critical'], markersize=4, markeredgecolor='white',
            markeredgewidth=1, label=f'標記（< 預期 {HOUR_RATIO:.0%} 或者斷咗）')
    ax.set_title('每小時 pass 數：2026-11-04 至 11-15')
    ax.set_ylabel('pass / 小時')
    ax.legend(loc='upper left', fontsize=8, ncol=3, bbox_to_anchor=(0, -0.12))
    paths.append(save_fig(fig, TOPIC, '3_detection_nov', w[['n', 'expected', 'flag']].reset_index(names='hour')))

    # 4. 預測誤差
    res = {k: v for k, v in ev.items() if 'wape' in v}
    names = list(res)
    vals = [res[k]['wape'] * 100 for k in names]
    order = np.argsort(vals)[::-1]
    fig, ax = plt.subplots(figsize=(7.5, 2.4))
    colors = [SERIES[0] if 'boosting' in names[i] else MUTED for i in order]
    ax.barh([names[i] for i in order], [vals[i] for i in order], height=0.55, color=colors)
    for y_, i in enumerate(order):
        ax.text(vals[i] + 0.2, y_, f'{vals[i]:.1f}%', va='center', fontsize=8.5, color=INK)
    ax.set_title('翌日每小時 pass 數預測誤差（WAPE，2026-10-05 起，異常日唔計）')
    ax.grid(axis='y', visible=False)
    ax.set_xlim(0, max(vals) * 1.18)
    paths.append(save_fig(fig, TOPIC, '4_forecast_error',
                          pd.DataFrame({'method': names, 'wape_pct': vals})))
    return paths


def main():
    p = load_passes()
    idx = health_index(p)
    rawd = raw_daily()

    # 第一輪：用健康指數做初步遮罩計預期，分類之後用「停機 + 收得差」再計一次
    h = hourly_counts(p)
    h = add_expectation(h, set(idx.index[idx['index'] < DEGRADED]))
    h, day = detect(h)
    idx = classify(idx, h, rawd)
    bad_days = set(idx.index[idx['cause'].isin(['outage', 'degraded'])])
    h = add_expectation(h.drop(columns=['expected', 'ratio', 'flag']), bad_days)
    h, day = detect(h)
    idx = classify(idx.drop(columns=[c for c in idx.columns
                                     if c not in ('expected', 'seen', 'index', 'passes')]), h, rawd)
    bad_days = set(idx.index[idx['cause'].isin(['outage', 'degraded'])])

    known = set(pd.to_datetime(KNOWN_LOW_DAYS))
    flagged = set(day.index[day['day_flag']])
    eval_days = set(day.index[day['exp'] > 0])
    det = []
    for ep in episodes(sorted(known & eval_days)):
        hit = h[h['date'].isin(ep) & h['flag']]
        first = hit.index.min() if len(hit) else None
        det.append({'episode': f'{ep[0].date()}~{ep[-1].date()}', 'days': len(ep),
                    'detected_days': int(sum(d in flagged for d in ep)),
                    'first_flag_jst': str(first) if first is not None else None,
                    'health_index_min': float(idx.loc[ep, 'index'].min())})
    false_pos = sorted(d.strftime('%Y-%m-%d') for d in flagged - known)

    h, ev, fc = forecast(h, bad_days)
    hc = h[['n', 'expected', 'flag']]
    daily = idx.join(rawd.drop(columns=['minutes', 'range_p95_km']), how='left')
    daily['bad'] = daily['cause'].isin(['outage', 'degraded'])
    daily.to_parquet(OUT / 'reception_daily.parquet')

    summary = {
        'health_index_median': float(idx['index'].median()),
        'days_by_cause': {c: sorted(d.strftime('%Y-%m-%d') for d in idx.index[idx['cause'] == c])
                          for c in ('outage', 'degraded', 'schedule')},
        'known_low_days_classified_bad': int(len(known & bad_days)),
        'known_low_days': len(known),
        'episodes': det,
        'hourly_detector_flagged_days_not_in_known_list': false_pos,
        'raw_daily_median': {c: float(rawd[c].median()) for c in rawd.columns},
        'raw_on_bad_days': idx.loc[idx.index.isin(bad_days) & idx['range_p95_km'].notna(),
                                   ['cause', 'n_ratio', 'minutes', 'range_p95_km']].round(2)
        .reset_index(names='date').assign(date=lambda x: x['date'].dt.strftime('%Y-%m-%d'))
        .to_dict('records'),
        'forecast': fc,
        'hourly_rows': int(len(hc)),
    }
    paths = charts(idx, rawd, h, day, fc, None)
    write_json('reception_metrics.json', summary)
    print(json.dumps(summary, ensure_ascii=False, indent=1, default=str))
    for path in paths:
        print(path)


if __name__ == '__main__':
    main()
