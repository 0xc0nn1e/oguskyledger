"""方向 1：規律班次準時度同延誤預測。

偏差 = 當日通過接收範圍嘅時刻（first_seen / last_seen 中點，JST）− 同一 callsign
喺同一時刻表季內前 28 日嘅中位數。正數 = 遲過平時。呢個係「通過時刻偏差」，
唔係官方延誤：起飛延誤、航路同高空風都會令佢變。

規律班次：callsign 出現 >= 60 日、基本每日一程、典型時刻喺 05:00–22:00 JST
（避開跨午夜：遲 90 分鐘都仲喺同一個 JST 日）。|偏差| > 90 分鐘當改點 / 唔同航班，另計。

ML：HistGradientBoosting，特徵只用預測嗰刻（班次平時通過時刻）已經知嘅嘢。
切法：train <= 09-30、valid 10 月、test 11 月起。
"""

import json

import numpy as np
import pandas as pd
import holidays
from sklearn.ensemble import HistGradientBoostingClassifier, HistGradientBoostingRegressor
from sklearn.metrics import mean_absolute_error, roc_auc_score

from common import (INK, INK2, JST, KNOWN_LOW_DAYS, MUTED, SERIES, load_passes, note, save_fig,
                    setup_matplotlib, write_json)

TOPIC = 'punctuality'
WINTER_START = pd.Timestamp('2026-10-25')   # IATA 冬季時刻表（10 月最後一個星期日）
MIN_DAYS = 60
WINDOW = '28D'
MIN_BASE_OBS = 5
IRREGULAR_MIN = 90
LATE_MIN = 15
TRAIN_END, VALID_END = pd.Timestamp('2026-09-30'), pd.Timestamp('2026-10-31')


def build_regular(p):
    """一 callsign 一日一行：通過時刻、偏差（未計 baseline 嘅欄先）。"""
    p = p[p['flight'].notna()].copy()
    mid = p['first_seen'] + (p['last_seen'] - p['first_seen']) / 2
    mid_jst = mid.dt.tz_convert(JST)
    p['date'] = mid_jst.dt.tz_localize(None).dt.normalize()
    p['minute'] = mid_jst.dt.hour * 60 + mid_jst.dt.minute + mid_jst.dt.second / 60
    p['mid'] = mid
    p = p[~p['date'].dt.strftime('%Y-%m-%d').isin(KNOWN_LOW_DAYS)]

    per_day = p.groupby(['flight', 'date']).size()
    stats = per_day.groupby('flight').agg(days='size', med_per_day='median')
    # 圓形平均：判斷典型時刻係咪喺 05:00–22:00
    ang = np.radians(p['minute'] / 1440 * 360)
    circ = (pd.DataFrame({'flight': p['flight'], 's': np.sin(ang), 'c': np.cos(ang)})
            .groupby('flight').mean())
    typical = (np.degrees(np.arctan2(circ['s'], circ['c'])) % 360) / 360 * 1440
    stats = stats.join(typical.rename('typical'))
    keep = stats[(stats['days'] >= MIN_DAYS) & (stats['med_per_day'] == 1)
                 & stats['typical'].between(300, 1320)].index
    p = p[p['flight'].isin(keep)]

    # 同日多過一個 pass：留 samples 最多嗰個
    p = p.sort_values(['flight', 'date', 'samples'], ascending=[True, True, False])
    multi = int(p.duplicated(['flight', 'date']).sum())
    p = p.drop_duplicates(['flight', 'date'], keep='first')
    p['season'] = np.where(p['date'] >= WINTER_START, 'winter', 'summer')
    return p.reset_index(drop=True), len(keep), multi


def add_baseline(r):
    """同季、前 28 日（唔包當日）嘅中位數；少過 5 個觀測就冇 baseline。"""
    r = r.sort_values(['flight', 'season', 'date']).copy()
    parts = []
    for _, g in r.groupby(['flight', 'season'], sort=False):
        s = g.set_index('date')['minute']
        roll = s.rolling(WINDOW, closed='left')
        parts.append(pd.DataFrame({'base': roll.median().values, 'base_n': roll.count().values},
                                  index=g.index))
    r = r.join(pd.concat(parts))
    r = r[r['base_n'] >= MIN_BASE_OBS].copy()
    r['dev'] = r['minute'] - r['base']
    return r


def add_features(r, all_valid):
    """預測嗰刻（班次平時通過時刻 base）已知嘅特徵。"""
    jp = holidays.Japan(years=[2026, 2027])
    r = r.sort_values(['flight', 'date']).copy()
    r['sched'] = r['date'] + pd.to_timedelta(r['base'], unit='m')        # naive JST
    r['actual'] = r['date'] + pd.to_timedelta(r['minute'], unit='m')
    r['weekday'] = r['date'].dt.day_of_week
    r['holiday'] = r['date'].dt.date.map(lambda d: d in jp).astype(int)
    r['base_hour'] = r['base'] / 60
    r['airline'] = r['flight'].str[:3]

    # 班次歷史：前 28 日（唔包當日）嘅平均偏差、遲到比例、波動
    hist = []
    for _, g in r.groupby('flight', sort=False):
        s = g.set_index('date')['dev'].clip(-IRREGULAR_MIN, IRREGULAR_MIN)
        roll = s.rolling(WINDOW, closed='left')
        late = (s >= LATE_MIN).astype(float).rolling(WINDOW, closed='left')
        hist.append(pd.DataFrame({'hist_mean': roll.mean().values, 'hist_std': roll.std().values,
                                  'hist_late': late.mean().values}, index=g.index))
    r = r.join(pd.concat(hist))

    # 今日已經過咗嘅班次（實際通過時刻喺 sched 前 5–120 分鐘）嘅平均偏差 = 系統 nowcast
    v = all_valid.sort_values('actual')
    t_ns = v['actual'].values.astype('datetime64[ns]').astype('int64')
    d_cum = np.concatenate([[0.0], np.cumsum(v['dev'].values)])
    sched_ns = r['sched'].values.astype('datetime64[ns]').astype('int64')
    m5, m120 = 5 * 60 * 10**9, 120 * 60 * 10**9
    lo = np.searchsorted(t_ns, sched_ns - m120, side='left')
    hi = np.searchsorted(t_ns, sched_ns - m5, side='left')
    n = hi - lo
    r['now_n'] = n
    r['now_dev'] = np.where(n > 0, (d_cum[hi] - d_cum[lo]) / np.maximum(n, 1), np.nan)

    # 同一架機今日上一程（喺 sched 前 30 分鐘或更早已經過咗）嘅偏差
    vv = all_valid[['icao', 'date', 'actual', 'dev']].sort_values('actual')
    rr = r[['icao', 'date', 'sched']].reset_index().sort_values('sched')
    rr['probe'] = rr['sched'] - pd.Timedelta(minutes=30)
    merged = pd.merge_asof(rr.sort_values('probe'), vv.rename(columns={'actual': 'prev_actual'}),
                           left_on='probe', right_on='prev_actual', by=['icao', 'date'],
                           direction='backward')
    merged = merged.set_index('index')
    r['prev_dev'] = merged['dev']
    r['prev_gap_h'] = (r['sched'] - merged['prev_actual']).dt.total_seconds() / 3600
    return r


def fit_models(r):
    feats = ['base_hour', 'weekday', 'holiday', 'hist_mean', 'hist_std', 'hist_late',
             'now_dev', 'now_n', 'prev_dev', 'prev_gap_h', 'operator', 'aircraft_type', 'airline']
    X = r[feats].copy()
    for c in ('operator', 'aircraft_type', 'airline'):
        top = X[c].value_counts().index[:40]
        X[c] = X[c].where(X[c].isin(top), 'other').fillna('other').astype('category')
    y = r['dev'].values
    tr = (r['date'] <= TRAIN_END).values
    va = ((r['date'] > TRAIN_END) & (r['date'] <= VALID_END)).values
    te = (r['date'] > VALID_END).values

    best = None
    for lr in (0.03, 0.06):
        for leaf in (31, 63):
            m = HistGradientBoostingRegressor(loss='absolute_error', learning_rate=lr,
                                              max_leaf_nodes=leaf, max_iter=600,
                                              early_stopping=False, l2_regularization=1.0,
                                              random_state=0)
            m.fit(X[tr], y[tr])
            mae = mean_absolute_error(y[va], m.predict(X[va]))
            if best is None or mae < best[0]:
                best = (mae, lr, leaf)
    _, lr, leaf = best
    trva = tr | va
    reg = HistGradientBoostingRegressor(loss='absolute_error', learning_rate=lr, max_leaf_nodes=leaf,
                                        max_iter=600, early_stopping=False, l2_regularization=1.0,
                                        random_state=0).fit(X[trva], y[trva])
    clf = HistGradientBoostingClassifier(learning_rate=lr, max_leaf_nodes=leaf, max_iter=400,
                                         early_stopping=False, l2_regularization=1.0,
                                         random_state=0).fit(X[trva], (y[trva] >= LATE_MIN))
    pred = reg.predict(X[te])
    yt = y[te]
    late = yt >= LATE_MIN
    rt = r[te]
    zero = np.zeros_like(yt)
    cands = {
        '全部估準時（0）': zero,
        '班次近 28 日平均偏差': rt['hist_mean'].fillna(0).values,
        '今日較早班次偏差（nowcast）': rt['now_dev'].fillna(0).values,
        '同一架機上一程偏差': rt['prev_dev'].fillna(0).values,
        'Gradient boosting（全部特徵）': pred,
    }
    mae = {k: float(mean_absolute_error(yt, v)) for k, v in cands.items()}
    auc = {k: float(roc_auc_score(late, v)) for k, v in cands.items() if k != '全部估準時（0）'}
    auc['Gradient boosting 分類器'] = float(roc_auc_score(late, clf.predict_proba(X[te])[:, 1]))
    imp = None
    try:
        from sklearn.inspection import permutation_importance
        sub = np.random.default_rng(0).choice(te.sum(), size=min(20000, te.sum()), replace=False)
        pi = permutation_importance(reg, X[te].iloc[sub], yt[sub], scoring='neg_mean_absolute_error',
                                    n_repeats=3, random_state=0)
        imp = sorted(zip(feats, pi.importances_mean), key=lambda t: -t[1])
    except Exception as e:  # 純附加資訊，計唔到唔阻主結果
        print('permutation importance 計唔到：', e)
    return {
        'n_train': int(tr.sum()), 'n_valid': int(va.sum()), 'n_test': int(te.sum()),
        'chosen': {'learning_rate': lr, 'max_leaf_nodes': leaf, 'valid_mae': float(best[0])},
        'test_mae': mae, 'test_auc_late15': auc,
        'test_late_rate': float(late.mean()),
        'r2_vs_zero': float(1 - np.mean((yt - pred) ** 2) / np.mean(yt ** 2)),
        'importance_mae_minutes': [(f, round(float(v), 3)) for f, v in (imp or [])],
    }


def charts(r, valid, metrics):
    plt = setup_matplotlib()
    paths = []

    # 1. 偏差分佈
    bins = np.arange(-60, 95, 5)
    counts, _ = np.histogram(valid['dev'].clip(-60, 89.9), bins=bins)
    fig, ax = plt.subplots(figsize=(7.5, 3.6))
    ax.bar(bins[:-1] + 2.5, counts, width=4.2, color=SERIES[0])
    ax.axvline(0, color=INK2, linewidth=1)
    ax.set_title('規律班次通過時刻偏差分佈')
    ax.set_xlabel('偏差（分鐘，正數 = 遲過平時；兩端已截）')
    ax.set_ylabel('班次・日')
    ax.yaxis.set_major_formatter(lambda v, _: f'{v / 1000:.0f}K' if v >= 1000 else f'{v:.0f}')
    med = valid['dev'].median()
    ax.annotate(f'中位數 {med:+.1f} 分鐘\n遲 ≥15 分鐘：{(valid["dev"] >= 15).mean():.1%}',
                xy=(0.98, 0.95), xycoords='axes fraction', ha='right', va='top', color=INK, fontsize=9)
    note(ax, '偏差 = 當日通過接收範圍時刻 − 同一班次同季前 28 日中位數；唔係官方延誤。', y=-0.22)
    paths.append(save_fig(fig, TOPIC, '1_deviation_hist',
                          pd.DataFrame({'bin_start_min': bins[:-1], 'count': counts})))

    # 2. 航空公司：遲 >= 15 分鐘比例
    g = valid.groupby('operator').agg(n=('dev', 'size'), late=('dev', lambda s: (s >= LATE_MIN).mean()),
                                      median=('dev', 'median'))
    g = g[g['n'] >= 1500].sort_values('late')
    fig, ax = plt.subplots(figsize=(7.5, 0.32 * len(g) + 1.2))
    ax.barh(g.index, g['late'] * 100, height=0.6, color=SERIES[0])
    for y_, v in enumerate(g['late'] * 100):
        ax.text(v + 0.3, y_, f'{v:.0f}%', va='center', fontsize=8.5, color=INK)
    ax.set_title(f'遲過平時 ≥{LATE_MIN} 分鐘嘅比例（按航空公司，≥1,500 班次・日）')
    ax.set_xlabel('%')
    ax.grid(axis='y', visible=False)
    note(ax, '同一班次自己同自己比：結構性改點唔計（|偏差| > 90 分鐘已剔走）。', y=-0.6 / len(g) * 4)
    paths.append(save_fig(fig, TOPIC, '2_late_share_by_operator', g.reset_index()))

    # 3. 按平時通過時刻（JST 小時）
    h = valid.assign(hour=(valid['base'] // 60).astype(int)).groupby('hour').agg(
        n=('dev', 'size'), mean=('dev', 'mean'), late=('dev', lambda s: (s >= LATE_MIN).mean()))
    h = h[h['n'] >= 300]
    fig, ax = plt.subplots(figsize=(7.5, 3.4))
    ax.plot(h.index, h['late'] * 100, color=SERIES[0], marker='o', markersize=4,
            markeredgecolor='white', markeredgewidth=1.5)
    top = h['late'].idxmax()
    ax.annotate(f'{top:02d}:00 時段 {h.loc[top, "late"]:.0%}', xy=(top, h.loc[top, 'late'] * 100),
                xytext=(0, 8), textcoords='offset points', ha='center', fontsize=9, color=INK)
    ax.set_title(f'遲 ≥{LATE_MIN} 分鐘比例 vs 班次平時通過時刻（JST）')
    ax.set_xlabel('平時通過時刻（小時）')
    ax.set_ylabel('%')
    ax.set_xticks(range(5, 23, 2))
    ax.set_ylim(0, h['late'].max() * 100 * 1.2)
    paths.append(save_fig(fig, TOPIC, '3_late_share_by_hour', h.reset_index()))

    # 4. 每日全系統平均偏差
    d = valid.groupby('date').agg(n=('dev', 'size'), mean=('dev', 'mean'),
                                  late=('dev', lambda s: (s >= LATE_MIN).mean()))
    d = d[d['n'] >= 200].asfreq('D')
    fig, ax = plt.subplots(figsize=(9, 3.4))
    ax.plot(d.index, d['late'] * 100, color=SERIES[0], linewidth=1.5)
    worst = d['late'].nlargest(4)
    for dt, v in worst.items():
        ax.plot(dt, v * 100, 'o', color=SERIES[0], markersize=5, markeredgecolor='white',
                markeredgewidth=1.5)
        ax.annotate(dt.strftime('%m-%d'), xy=(dt, v * 100), xytext=(0, 6), textcoords='offset points',
                    ha='center', fontsize=8.5, color=INK)
    ax.set_title(f'每日遲 ≥{LATE_MIN} 分鐘嘅規律班次比例')
    ax.set_ylabel('%')
    ax.set_ylim(bottom=0)
    note(ax, '斷開位 = 收訊異常日（已剔走）或者當日規律班次少過 200 個。', y=-0.14)
    paths.append(save_fig(fig, TOPIC, '4_daily_late_share', d.reset_index()))

    # 5. 延誤傳遞：同一架機同日上一程偏差 vs 今程偏差
    m = r.dropna(subset=['prev_dev'])
    m = m[m['prev_dev'].abs() <= IRREGULAR_MIN]
    edges = [-90, -30, -15, -5, 5, 15, 30, 60, 90]
    m = m.assign(b=pd.cut(m['prev_dev'], edges))
    t = m.groupby('b', observed=True).agg(n=('dev', 'size'), mean=('dev', 'mean'),
                                          late=('dev', lambda s: (s >= LATE_MIN).mean()))
    labels = ['<-30', '-30~-15', '-15~-5', '±5', '5~15', '15~30', '30~60', '60~90']
    fig, ax = plt.subplots(figsize=(7.5, 3.4))
    ax.plot(range(len(t)), t['mean'], color=SERIES[0], marker='o', markersize=5,
            markeredgecolor='white', markeredgewidth=1.5)
    ax.axhline(0, color=INK2, linewidth=1)
    ax.set_xticks(range(len(t)), labels[:len(t)])
    ax.set_title('同一架機：上一程偏差 vs 今程平均偏差')
    ax.set_xlabel('上一程偏差（分鐘）')
    ax.set_ylabel('今程平均偏差（分鐘）')
    rho = m[['prev_dev', 'dev']].corr(method='spearman').iloc[0, 1]
    ax.annotate(f'Spearman ρ = {rho:.2f}，n = {len(m):,}', xy=(0.02, 0.95), xycoords='axes fraction',
                va='top', fontsize=9, color=INK)
    # 左下角係咪改點：睇第二日同一班次仲係咪早 >= 15 分鐘
    nxt = r.set_index(['flight', 'date'])['dev']
    def early_next_day(df):
        idx = list(zip(df['flight'], df['date'] + pd.Timedelta(days=1)))
        return (pd.Series(nxt.reindex(idx).values).dropna() <= -LATE_MIN).mean()
    e_grp, e_all = early_next_day(m[m['prev_dev'] < -30]), early_next_day(r)
    note(ax, f'上一程早 >30 分鐘嗰組，第二日同一班次仍然早 ≥{LATE_MIN} 分鐘嘅有 {e_grp:.0%}'
             f'（全體 {e_all:.0%}）：好多係改點後 baseline 未追到，唔係早到傳遞。', y=-0.22)
    paths.append(save_fig(fig, TOPIC, '5_delay_propagation',
                          t.reset_index().assign(b=lambda x: x['b'].astype(str))))

    # 6. 模型 vs baseline（test：11 月起）
    mae = pd.Series(metrics['test_mae']).sort_values(ascending=False)
    fig, ax = plt.subplots(figsize=(7.5, 2.9))
    colors = [SERIES[0] if 'boosting' in k else MUTED for k in mae.index]
    ax.barh(mae.index, mae.values, height=0.55, color=colors)
    for y_, v in enumerate(mae.values):
        ax.text(v + 0.1, y_, f'{v:.2f}', va='center', fontsize=8.5, color=INK)
    ax.set_title('預測偏差嘅平均絕對誤差（test：11 月起，分鐘）')
    ax.grid(axis='y', visible=False)
    ax.set_xlim(0, mae.max() * 1.15)
    paths.append(save_fig(fig, TOPIC, '6_model_mae', mae.rename('mae').reset_index()))
    return paths


def main():
    p = load_passes()
    r, n_flights, multi = build_regular(p)
    r = add_baseline(r)
    valid = r[r['dev'].abs() <= IRREGULAR_MIN].copy()
    irregular = float(1 - len(valid) / len(r))
    valid['actual'] = valid['date'] + pd.to_timedelta(valid['minute'], unit='m')
    feat = add_features(valid, valid)
    metrics = fit_models(feat)

    summary = {
        'regular_callsigns': n_flights,
        'flight_days_with_baseline': int(len(r)),
        'dropped_extra_passes_same_day': multi,
        'irregular_share_abs_dev_gt_90': irregular,
        'deviation_quantiles': {q: float(valid['dev'].quantile(q)) for q in (.1, .25, .5, .75, .9)},
        'late15_share': float((valid['dev'] >= LATE_MIN).mean()),
        'early15_share': float((valid['dev'] <= -LATE_MIN).mean()),
        'by_month_late15': {str(k)[:7]: float(v) for k, v in
                            valid.groupby(valid['date'].dt.to_period('M'))['dev']
                            .apply(lambda s: (s >= LATE_MIN).mean()).items()},
        'by_weekday_late15': {int(k): float(v) for k, v in
                              valid.groupby(valid['date'].dt.day_of_week)['dev']
                              .apply(lambda s: (s >= LATE_MIN).mean()).items()},
        'propagation_spearman': float(feat.dropna(subset=['prev_dev'])[['prev_dev', 'dev']]
                                      .corr(method='spearman').iloc[0, 1]),
        'propagation_pairs': int(feat['prev_dev'].notna().sum()),
        'model': metrics,
    }
    paths = charts(feat, valid, metrics)
    write_json('punctuality_metrics.json', summary)
    print(json.dumps(summary, ensure_ascii=False, indent=1, default=str))
    for path in paths:
        print(path)


if __name__ == '__main__':
    main()
