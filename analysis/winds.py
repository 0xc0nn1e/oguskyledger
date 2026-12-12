"""方向 2：飛機廣播嘅高空風同氣溫（Mode S EHS / ADS-B，readsb 推算嘅 ws / wd / oat）。

A. QC：|roll| < 5°、seen < 10 秒、ws <= 250 kt；氣溫只用 mach >= 0.4（低速時 readsb 推算嘅 oat 唔準）。
B. 每 2,000 ft 一層：每日中位數風速、u/v；急流核（FL200 以上最大風速）嘅強度同高度時間序列。
C. 驗證：NOAA IGRA v2 探空（data/analysis/external/igra/），揀離接收機最近嘅站，
   用站 150 km 內、00/12 UTC ±1.5 小時嘅飛機觀測，按壓力（alt_baro 係氣壓高度）內插探空風再比較。
D. ML 風場內插：留一架機出嚟（GroupKFold 按 icao）預測佢嘅風，比較同日同層中位數、kNN、
   Gaussian process（每 6 小時一個窗）、HistGradientBoosting。指標：向量 RMSE（kt）。
E. 東行 vs 西行對地速度（FL300–FL400）：急流點樣拖慢西行航班。
"""

import io
import json
import zipfile

import numpy as np
import pandas as pd
from sklearn.ensemble import HistGradientBoostingRegressor
from sklearn.gaussian_process import GaussianProcessRegressor
from sklearn.gaussian_process.kernels import RBF, ConstantKernel, WhiteKernel
from sklearn.model_selection import GroupKFold
from sklearn.neighbors import KNeighborsRegressor

from common import (EXTERNAL, INK, INK2, MUTED, OUT, SEQ, SERIES, gc_distance_km, load_raw, note, receiver,
                    save_fig, setup_matplotlib, to_local_km, write_json)

TOPIC = 'winds'
KT_PER_MS = 1.943844
BAND = 2000
IGRA = EXTERNAL / 'igra'


# ---------------------------------------------------------------- 資料

def load_winds():
    cols = ['seen_at', 'icao', 'alt_baro', 'ws', 'wd', 'oat', 'mach', 'roll', 'gs', 'track',
            'seen', 'lat', 'lon', 'nav_qnh', 'ground']
    raw = load_raw(columns=cols)
    w = raw[raw['ws'].notna() & raw['wd'].notna() & raw['alt_baro'].notna() & ~raw['ground']]
    n_all = len(w)
    w = w[(w['roll'].abs() < 5) & (w['seen'] < 10) & (w['ws'] <= 250) & (w['alt_baro'] > 1000)].copy()
    rad = np.radians(w['wd'].astype(float))
    w['u'] = -w['ws'] * np.sin(rad)   # 向東為正
    w['v'] = -w['ws'] * np.cos(rad)   # 向北為正
    w['band'] = (w['alt_baro'] // BAND * BAND).astype(int)
    w['day'] = w['seen_at'].dt.tz_convert('UTC').dt.tz_localize(None).dt.normalize()
    return raw, w, n_all


def pressure_hpa(alt_ft):
    """氣壓高度（ft）→ hPa（ISA；36,089 ft 以上用平流層公式）。"""
    h = np.asarray(alt_ft, dtype=float)
    tropo = 1013.25 * (1 - 6.87559e-6 * h) ** 5.25588
    strato = 226.32 * np.exp(-(h - 36089.24) / 20805.8)
    return np.where(h <= 36089.24, tropo, strato)


def isa_temp(alt_ft):
    h = np.asarray(alt_ft, dtype=float)
    return np.where(h <= 36089.24, 15 - 1.98 * h / 1000, -56.5)


# ---------------------------------------------------------------- 探空

def station_list():
    rows = []
    for line in (IGRA / 'igra2-station-list.txt').read_text(encoding='latin-1').splitlines():
        if line.startswith('JAM'):
            sid = line[0:11]
            if not (IGRA / f'{sid}-data-beg2026.txt.zip').exists():
                continue  # 2026 年冇探空（已停用嘅站）
            rows.append({'id': sid, 'lat': float(line[12:20]), 'lon': float(line[21:30]),
                         'name': line[41:71].strip()})
    return pd.DataFrame(rows)


def read_igra(station_id):
    path = IGRA / f'{station_id}-data-beg2026.txt.zip'
    with zipfile.ZipFile(path) as z:
        text = io.TextIOWrapper(z.open(z.namelist()[0]), encoding='latin-1')
        recs, cur = [], None
        for line in text:
            if line.startswith('#'):
                y, m, d, hh = int(line[13:17]), int(line[18:20]), int(line[21:23]), int(line[24:26])
                cur = pd.Timestamp(year=y, month=m, day=d, hour=hh) if hh != 99 else None
                continue
            if cur is None:
                continue
            press, wdir, wspd = int(line[9:15]), int(line[40:45]), int(line[46:51])
            temp = int(line[22:27])
            if press <= 0 or wdir < 0 or wspd < 0 or wdir > 360:
                continue
            recs.append((cur, press / 100, wdir, wspd / 10 * KT_PER_MS,
                         temp / 10 if temp > -8888 else np.nan))
    s = pd.DataFrame(recs, columns=['time', 'p', 'wdir', 'wspd', 'temp'])
    rad = np.radians(s['wdir'])
    s['u'], s['v'] = -s['wspd'] * np.sin(rad), -s['wspd'] * np.cos(rad)
    return s


def validate_sonde(w):
    st = station_list()
    lat0, lon0 = receiver()
    st['d_rx'] = gc_distance_km(lat0, lon0, st['lat'].values, st['lon'].values)
    near = st.sort_values('d_rx').iloc[0]
    sonde = read_igra(near['id'])
    obs = w.dropna(subset=['lat', 'lon']).copy()
    obs['d_st'] = gc_distance_km(near['lat'], near['lon'], obs['lat'].values, obs['lon'].values)
    obs = obs[obs['d_st'] <= 150]
    t = obs['seen_at'].dt.tz_convert('UTC').dt.tz_localize(None)
    nominal = t.dt.round('12h')
    obs = obs[(t - nominal).abs() <= pd.Timedelta(minutes=90)].assign(nominal=nominal)
    obs['p'] = pressure_hpa(obs['alt_baro'])
    rows = []
    for when, g in obs.groupby('nominal'):
        s = sonde[sonde['time'] == when].sort_values('p')
        if len(s) < 5:
            continue
        lp = np.log(s['p'].values)
        x = np.log(g['p'].values)
        inside = (x >= lp.min()) & (x <= lp.max())
        if not inside.any():
            continue
        gi = g[inside]
        su = np.interp(x[inside], lp, s['u'].values)
        sv = np.interp(x[inside], lp, s['v'].values)
        rows.append(pd.DataFrame({'time': when, 'alt': gi['alt_baro'].values, 'icao': gi['icao'].values,
                                  'au': gi['u'].values, 'av': gi['v'].values, 'su': su, 'sv': sv,
                                  'd_st': gi['d_st'].values}))
    m = pd.concat(rows, ignore_index=True)
    m['a_spd'], m['s_spd'] = np.hypot(m['au'], m['av']), np.hypot(m['su'], m['sv'])
    m['vec_err'] = np.hypot(m['au'] - m['su'], m['av'] - m['sv'])
    m['layer'] = pd.cut(m['alt'], [0, 10000, 20000, 30000, 50000],
                        labels=['<10k ft', '10–20k ft', '20–30k ft', '≥30k ft'])
    by = m.groupby('layer', observed=True).agg(
        n=('vec_err', 'size'), soundings=('time', 'nunique'),
        speed_bias_kt=('a_spd', lambda s: float((s - m.loc[s.index, 's_spd']).mean())),
        vec_rmse_kt=('vec_err', lambda e: float(np.sqrt((e ** 2).mean()))))
    return near, m, by


# ---------------------------------------------------------------- ML 內插

def interp_benchmark(w, days=14, max_n=24000, seed=0):
    d = w[w['day'] >= w['day'].max() - pd.Timedelta(days=days - 1)].dropna(subset=['lat', 'lon']).copy()
    if len(d) > max_n:
        d = d.sample(max_n, random_state=seed)
    d['x'], d['y'] = to_local_km(d['lat'], d['lon'])
    t0 = d['seen_at'].min()
    d['t'] = (d['seen_at'] - t0).dt.total_seconds() / 3600
    d['akft'] = d['alt_baro'] / 1000
    d['hour'] = d['seen_at'].dt.hour
    d['win'] = (d['t'] // 6).astype(int)
    X = d[['x', 'y', 'akft', 't']].values
    scale = np.array([50.0, 50.0, 2.0, 1.5])     # km、km、千呎、小時：大致等價嘅「距離」
    Y = d[['u', 'v']].values
    groups = d['icao'].values
    pred = {k: np.full_like(Y, np.nan) for k in ('同日同層中位數', 'kNN（k=15）', 'Gaussian process', 'Gradient boosting')}

    # GP kernel：喺一個窗度 fit 一次超參數，之後固定（每窗只做 Cholesky）
    rng = np.random.default_rng(seed)
    w0 = d[d['win'] == d['win'].value_counts().idxmax()]
    s0 = w0.sample(min(600, len(w0)), random_state=seed)
    # normalize_y=True：目標已標準化，amplitude 同 noise 嘅 bounds 用無單位數
    k0 = (ConstantKernel(1.0, (1e-2, 1e2))
          * RBF([100, 100, 3, 3], [(5, 2000), (5, 2000), (0.3, 30), (0.2, 72)])
          + WhiteKernel(0.1, (1e-4, 1.0)))
    gp0 = GaussianProcessRegressor(k0, normalize_y=True, n_restarts_optimizer=2, random_state=seed)
    gp0.fit(s0[['x', 'y', 'akft', 't']].values, s0[['u', 'v']].values)
    kernel = gp0.kernel_

    for tr, te in GroupKFold(n_splits=5).split(X, Y, groups):
        dtr, dte = d.iloc[tr], d.iloc[te]
        med = dtr.groupby(['day', 'band'])[['u', 'v']].median()
        key = pd.MultiIndex.from_arrays([dte['day'], dte['band']])
        pred['同日同層中位數'][te] = med.reindex(key).values
        knn = KNeighborsRegressor(n_neighbors=15, weights='distance').fit(X[tr] / scale, Y[tr])
        pred['kNN（k=15）'][te] = knn.predict(X[te] / scale)
        for j in (0, 1):
            gbm = HistGradientBoostingRegressor(max_iter=500, learning_rate=0.08, max_leaf_nodes=63,
                                                random_state=seed)
            gbm.fit(d.iloc[tr][['x', 'y', 'akft', 't', 'hour']], Y[tr, j])
            pred['Gradient boosting'][te, j] = gbm.predict(d.iloc[te][['x', 'y', 'akft', 't', 'hour']])
        for win in np.unique(d['win'].values[te]):
            mtr = tr[d['win'].values[tr] == win]
            mte = te[d['win'].values[te] == win]
            if len(mtr) < 30:
                continue
            if len(mtr) > 800:
                mtr = rng.choice(mtr, 800, replace=False)
            gp = GaussianProcessRegressor(kernel, optimizer=None, normalize_y=True)
            gp.fit(X[mtr], Y[mtr])
            pred['Gaussian process'][mte] = gp.predict(X[mte])

    ok = np.all([~np.isnan(p[:, 0]) for p in pred.values()], axis=0)
    res = {k: float(np.sqrt(np.mean(np.sum((p[ok] - Y[ok]) ** 2, axis=1)))) for k, p in pred.items()}
    return {'n': int(ok.sum()), 'days': days, 'aircraft': int(d['icao'].nunique()),
            'vector_rmse_kt': res, 'gp_kernel': str(kernel)}


# ---------------------------------------------------------------- 圖

def charts(w, temp, prof_month, jet, m, by, near, bench, ew, daily):
    plt = setup_matplotlib()
    paths = []

    # 1. 每月平均風速垂直剖面
    fig, ax = plt.subplots(figsize=(6.2, 4.6))
    for i, (mon, g) in enumerate(prof_month.groupby('month')):
        ax.plot(g['speed'], g['band'] / 1000 + 1, color=SERIES[i],
                label=f'{mon}（最大 {g["speed"].max():.0f} kt）')
    ax.set_title('每月風速垂直剖面（每 2,000 ft 中位數）')
    ax.set_xlabel('風速（kt）')
    ax.set_ylabel('氣壓高度（千呎）')
    ax.legend(loc='lower right', fontsize=8.5)
    note(ax, f'readsb 由飛機廣播嘅 TAS／航向同對地速度推算；QC 後 {len(w):,} 個觀測。', y=-0.13)
    paths.append(save_fig(fig, TOPIC, '1_profile_by_month', prof_month))

    # 2. 急流核：強度同高度（small multiples，唔用雙軸）
    fig, axes = plt.subplots(2, 1, figsize=(9, 4.8), sharex=True)
    axes[0].plot(jet.index, jet['speed'], color=SERIES[0], linewidth=1.5)
    axes[0].set_title('每日 FL200 以上最大風速（kt）', fontsize=10.5)
    pk = jet['speed'].idxmax()
    axes[0].annotate(f'{pk:%m-%d} {jet.loc[pk, "speed"]:.0f} kt', xy=(pk, jet.loc[pk, 'speed']),
                     xytext=(0, 6), textcoords='offset points', ha='center', fontsize=8.5, color=INK)
    axes[1].plot(jet.index, jet['band'] / 1000 + 1, color=SERIES[0], linewidth=1.5)
    axes[1].set_title('急流核高度（千呎）', fontsize=10.5)
    note(axes[1], f'{(jet["band"] >= 40000).mean():.0%} 日最大風速出現喺 40,000 ft 或以上嗰層：'
                  '飛機好少飛得更高，真正核心可能仲高。', y=-0.2)
    fig.suptitle('急流核強度同高度（每日）', x=0.06, ha='left', fontsize=12, fontweight='semibold',
                 color=INK)
    fig.tight_layout()
    paths.append(save_fig(fig, TOPIC, '2_jet_core_daily', jet.reset_index(names='day')))

    # 3. 探空驗證
    fig, ax = plt.subplots(figsize=(5.6, 5.0))
    ax.scatter(m['s_spd'], m['a_spd'], s=6, color=SERIES[0], alpha=0.25, linewidths=0)
    lim = float(np.nanpercentile(np.r_[m['s_spd'], m['a_spd']], 99.5)) * 1.05
    ax.plot([0, lim], [0, lim], color=INK2, linewidth=1)
    ax.set_xlim(0, lim)
    ax.set_ylim(0, lim)
    ax.set_xlabel(f'探空風速（kt，{near["name"].title()}）')
    ax.set_ylabel('飛機推算風速（kt）')
    ax.set_title('飛機推算風速 vs 探空')
    rmse = float(np.sqrt((m['vec_err'] ** 2).mean()))
    ax.annotate(f'n = {len(m):,}（{m["time"].nunique()} 次探空）\n向量 RMSE {rmse:.1f} kt',
                xy=(0.03, 0.97), xycoords='axes fraction', va='top', fontsize=9, color=INK)
    note(ax, '站 150 km 內、00/12 UTC ±90 分鐘；差異包埋時空距離，唔係純量度誤差。', y=-0.14)
    paths.append(save_fig(fig, TOPIC, '3_sonde_validation', by.reset_index()))

    # 4. 內插方法比較
    r = pd.Series(bench['vector_rmse_kt']).sort_values(ascending=False)
    best = r.idxmin()
    fig, ax = plt.subplots(figsize=(7.5, 2.6))
    ax.barh(r.index, r.values, height=0.55, color=[SERIES[0] if k == best else MUTED for k in r.index])
    for y_, v in enumerate(r.values):
        ax.text(v + 0.2, y_, f'{v:.1f}', va='center', fontsize=8.5, color=INK)
    ax.set_title(f'留一架機出嚟：預測佢嘅風（向量 RMSE，kt；近 {bench["days"]} 日）')
    ax.grid(axis='y', visible=False)
    ax.set_xlim(0, r.max() * 1.15)
    paths.append(save_fig(fig, TOPIC, '4_interpolation_rmse', r.rename('rmse_kt').reset_index()))

    # 5. 東行 vs 西行對地速度
    fig, ax = plt.subplots(figsize=(8, 3.4))
    for i, (lab, g) in enumerate(ew.groupby('dir')):
        ax.plot(g['week'], g['gs'], color=SERIES[i], marker='o', markersize=4, markeredgecolor='white',
                markeredgewidth=1.2, label=lab)
        last = g.iloc[-1]
        ax.annotate(f'{lab} {last["gs"]:.0f} kt', xy=(last['week'], last['gs']), xytext=(6, 0),
                    textcoords='offset points', va='center', fontsize=8.5, color=INK)
    ax.set_title('FL300–FL400 對地速度中位數（每週）')
    ax.set_ylabel('kt')
    ax.legend(loc='upper left', fontsize=8.5)
    paths.append(save_fig(fig, TOPIC, '5_east_west_groundspeed', ew))

    # 6. 氣溫剖面 vs ISA
    fig, ax = plt.subplots(figsize=(6.2, 4.6))
    hs = np.arange(0, 46000, 1000)
    ax.plot(isa_temp(hs), hs / 1000, color=MUTED, linewidth=1.5, label='ISA 標準大氣')
    for i, (mon, g) in enumerate(temp.groupby('month')):
        ax.plot(g['oat'], g['band'] / 1000 + 1, color=SERIES[i], label=mon)
    ax.set_title('每月氣溫垂直剖面（mach ≥ 0.4）')
    ax.set_xlabel('外界氣溫（°C）')
    ax.set_ylabel('氣壓高度（千呎）')
    ax.legend(loc='upper right', fontsize=8.5)
    paths.append(save_fig(fig, TOPIC, '6_temperature_profile', temp))

    # 7. 時間–高度剖面（每日每層中位數；觀測唔夠就留白）
    import matplotlib.dates as mdates
    from matplotlib.colors import LinearSegmentedColormap
    cmap = LinearSegmentedColormap.from_list('seq', [SEQ[k] for k in sorted(SEQ)])
    piv = daily[daily['n'] >= 20].pivot(index='band', columns='day', values='speed')
    days = pd.date_range(piv.columns.min(), piv.columns.max(), freq='D')
    bands = np.arange(piv.index.min(), piv.index.max() + BAND, BAND)
    piv = piv.reindex(index=bands, columns=days)
    xe = mdates.date2num(pd.date_range(days[0], periods=len(days) + 1, freq='D').to_pydatetime())
    ye = np.r_[bands, bands[-1] + BAND] / 1000
    fig, ax = plt.subplots(figsize=(10, 4.2))
    mesh = ax.pcolormesh(xe, ye, np.ma.masked_invalid(piv.to_numpy()), cmap=cmap, shading='flat')
    ax.xaxis_date()
    ax.xaxis.set_major_locator(mdates.DayLocator(bymonthday=[1, 15]))
    ax.xaxis.set_major_formatter(mdates.DateFormatter('%m-%d'))
    ax.grid(False)
    cb = fig.colorbar(mesh, ax=ax, pad=0.01)
    cb.set_label('風速中位數（kt）', color=INK2)
    cb.outline.set_visible(False)
    ax.set_ylabel('氣壓高度（千呎）')
    ax.set_title('每日風速時間–高度剖面（每 2,000 ft 中位數）')
    note(ax, '空白 = 嗰日嗰層觀測少過 20 個；IQR 同 u/v 分量喺 CSV。', y=-0.13)
    paths.append(save_fig(fig, TOPIC, '7_time_height', daily))
    return paths


def main():
    raw, w, n_all = load_winds()
    w['month'] = w['day'].dt.strftime('%Y-%m')
    prof_month = (w.groupby(['month', 'band']).agg(speed=('ws', 'median'), u=('u', 'median'),
                                                   v=('v', 'median'), n=('ws', 'size'))
                  .reset_index())
    prof_month = prof_month[prof_month['n'] >= 200]

    daily = w.groupby(['day', 'band']).agg(
        speed=('ws', 'median'), q25=('ws', lambda v: v.quantile(0.25)), q75=('ws', lambda v: v.quantile(0.75)),
        u=('u', 'median'), v=('v', 'median'), n=('ws', 'size')).reset_index()
    daily.to_parquet(OUT / 'winds_daily_profile.parquet', index=False)
    hi = daily[(daily['band'] >= 20000) & (daily['n'] >= 20)]
    jet = hi.loc[hi.groupby('day')['speed'].idxmax()].set_index('day')[['speed', 'band', 'n']]

    t = raw[raw['oat'].notna() & (raw['mach'] >= 0.4) & raw['alt_baro'].notna() & ~raw['ground']].copy()
    t['band'] = (t['alt_baro'] // BAND * BAND).astype(int)
    t['month'] = t['seen_at'].dt.tz_convert('UTC').dt.strftime('%Y-%m')
    temp = t.groupby(['month', 'band']).agg(oat=('oat', 'median'), n=('oat', 'size')).reset_index()
    temp = temp[temp['n'] >= 200]

    near, m, by = validate_sonde(w)
    bench = interp_benchmark(w)

    c = raw[raw['alt_baro'].between(30000, 40000) & raw['gs'].notna() & raw['track'].notna()].copy()
    c['dir'] = np.select([c['track'].between(45, 135), c['track'].between(225, 315)],
                         ['東行', '西行'], default='')
    c = c[c['dir'] != '']
    c['week'] = c['seen_at'].dt.tz_convert('UTC').dt.tz_localize(None).dt.to_period('W').dt.start_time
    ew = c.groupby(['dir', 'week']).agg(gs=('gs', 'median'), n=('gs', 'size')).reset_index()
    ew = ew[ew['n'] >= 200]

    hw = w[w['band'] >= 30000]
    cruise = w[w['band'].between(30000, 38000) & w['gs'].notna() & w['track'].notna()]
    west = float((hw['wd'].between(225, 315)).mean())
    qnh = raw[raw['nav_qnh'].notna() & (raw['alt_baro'] < 14000)]
    qd = qnh.groupby(qnh['seen_at'].dt.tz_convert('UTC').dt.date)['nav_qnh'].median()

    summary = {
        'wind_obs_before_qc': int(n_all), 'wind_obs_after_qc': int(len(w)),
        'aircraft_with_wind': int(w['icao'].nunique()),
        'share_westerly_at_fl300_plus': west,
        'jet_core': {'max_kt': float(jet['speed'].max()), 'max_day': str(jet['speed'].idxmax().date()),
                     'median_kt_by_month': {k: float(v) for k, v in
                                            jet.groupby(jet.index.strftime('%Y-%m'))['speed'].median().items()},
                     'median_core_ft': float(jet['band'].median() + BAND / 2)},
        'sonde': {'station': near['name'], 'pairs': int(len(m)), 'soundings': int(m['time'].nunique()),
                  'vector_rmse_kt': float(np.sqrt((m['vec_err'] ** 2).mean())),
                  'speed_bias_kt': float((m['a_spd'] - m['s_spd']).mean()),
                  'by_layer': by.round(2).reset_index().astype({'layer': str}).to_dict('records')},
        'interpolation': bench,
        'east_west_gs_median_kt': c.groupby('dir')['gs'].median().round(1).to_dict(),
        'east_west_gs_by_month': c.groupby([c['seen_at'].dt.tz_convert('UTC').dt.strftime('%Y-%m'), 'dir'])['gs']
        .median().round(1).unstack().to_dict('index'),
        'qnh_daily': {'n_days': int(len(qd)), 'min': [str(qd.idxmin()), float(qd.min())],
                      'max': [str(qd.idxmax()), float(qd.max())]},
        'oat_minus_isa_by_band_c': temp.assign(d=temp['oat'] - isa_temp(temp['band'] + BAND / 2))
        .pivot(index='band', columns='month', values='d').round(1).loc[[10000, 20000, 30000, 36000]]
        .to_dict('index'),
        # 10,000–30,000 ft 線性擬合；ISA = -1.98 °C / 1,000 ft
        'lapse_rate_c_per_kft': {mon: round(float(np.polyfit(g['band'] + BAND / 2, g['oat'], 1)[0] * 1000), 2)
                                 for mon, g in temp[temp['band'].between(10000, 30000)].groupby('month')},
        'jet_core_at_or_above_fl400_share': float((jet['band'] >= 40000).mean()),
        # 注意：readsb 嘅風本身由對地速度推算，呢個 R² 係分解，唔係獨立驗證
        'gs_r2_from_tailwind_fl300_380': float(np.corrcoef(
            cruise['gs'], -cruise['ws'] * np.cos(np.radians(cruise['wd'] - cruise['track'])))[0, 1] ** 2),
    }
    paths = charts(w, temp, prof_month, jet, m, by, near, bench, ew, daily)
    write_json('winds_metrics.json', summary)
    print(json.dumps(summary, ensure_ascii=False, indent=1, default=str))
    for path in paths:
        print(path)


if __name__ == '__main__':
    main()
