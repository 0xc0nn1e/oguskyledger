"""方向 3b：航跡聚類、航線方向驗證、目的地分類。

A. 切段：同一 icao 相隔 > 20 分鐘就係新一段（同 PASS_GAP_MINUTES）；只用 seen_pos <= 30 秒嘅新鮮定位，
   留 >= 5 個定位點、路徑 >= 30 km、冇瞬移（> 1,500 km/h）嘅段；按沿路距離重取樣 8 點（相對接收機 km）。
   （每段新鮮定位點中位數得 4 個：好多機只係掠過接收範圍邊。）
B. 航線方向驗證：VRS 同 FR24（舊快照）嘅起訖，邊個同飛機實際移動一致：
   「近咗目的地 + 遠離咗出發地」合計 >= +20 km 算一致、<= -20 km 算相反，中間唔判。
C. 聚類：PCA 6 維之後 HDBSCAN，對照同 k 嘅 KMeans；用 VRS 目的地區域同航線量純度同 AMI。
   HDBSCAN 對參數好敏感（min_cluster_size 60 會有一個 cluster 食晒 64%），所以另外記低敏感度。
D. 分類：由航跡估目的地區域。HistGradientBoosting vs KMeans cluster 多數 vs 全體多數；GroupKFold 按 icao。
圖一律用相對接收機嘅 km，冇底圖、冇絕對經緯度。只寫分析檔，唔寫 DB。
"""

import json
import re
import warnings

import numpy as np
import pandas as pd
from sklearn.cluster import HDBSCAN, KMeans
from sklearn.decomposition import PCA
from sklearn.ensemble import HistGradientBoostingClassifier
from sklearn.metrics import (accuracy_score, adjusted_mutual_info_score, balanced_accuracy_score,
                             confusion_matrix, f1_score)
from sklearn.model_selection import GroupKFold

from common import (INK, INK2, MUTED, OUT, SEQ, SERIES, gc_distance_km, load_passes, load_raw, note,
                    receiver, save_fig, setup_matplotlib, to_local_km, write_json)
from routes import MAX_KM, load_vrs, min_dist_to_route, normalise

TOPIC = 'tracks'
GAP = pd.Timedelta(minutes=20)
NPTS = 8
MIN_POS = 5
MIN_PATH_KM = 30
MAX_KMH = 1500
FRESH_S = 30
JUDGE_KM = 20
SAMPLE = 40000  # 大過段數 = 全部用
SEED = 0
_IATA_RE = re.compile(r'\(([A-Z0-9]{3})\)')
TOKYO = {'RJTT', 'RJAA'}
XCOLS = [f'x{j}' for j in range(NPTS)]
YCOLS = [f'y{j}' for j in range(NPTS)]


def region(code):
    """ICAO 機場碼 → 目的地區域（按 ICAO 前綴）。"""
    if not isinstance(code, str) or len(code) != 4:
        return None
    p1, p2 = code[0], code[:2]
    if code in TOKYO:
        return '東京（羽田／成田）'
    if p2 in ('RJ', 'RO'):
        return '日本其他'
    if p2 == 'RK':
        return '韓國'
    if p2 in ('RC', 'VH', 'VM'):
        return '台港澳'
    if p1 == 'Z' and p2 not in ('ZK', 'ZM'):
        return '中國大陸'
    if p2 in ('RP', 'VT', 'VV', 'VL', 'VD', 'VY') or p1 == 'W':
        return '東南亞'
    if p1 in ('K', 'C') or p2 in ('PA', 'MM'):
        return '北美'
    if p2 in ('PH', 'PG', 'PK', 'PT', 'PW') or p1 in ('Y', 'N'):
        return '太平洋／大洋洲'
    if p1 in ('E', 'L', 'U', 'O'):
        return '歐洲／俄羅斯／中東'
    return '其他'


# ---------------------------------------------------------------- A. 切段

def fresh_positions():
    raw = load_raw(columns=['seen_at', 'icao', 'flight', 'lat', 'lon', 'alt_baro', 'gs', 'seen_pos', 'ground'])
    pos = raw[raw['lat'].notna() & raw['lon'].notna() & ~raw['ground'].astype(bool)]
    n_pos = len(pos)
    pos = pos[pos['seen_pos'].isna() | (pos['seen_pos'] <= FRESH_S)]
    pos = pos.sort_values(['icao', 'seen_at']).reset_index(drop=True)
    pos['x'], pos['y'] = to_local_km(pos['lat'], pos['lon'])
    pos = pos[np.hypot(pos['x'], pos['y']) <= 500]
    same = (pos['icao'].eq(pos['icao'].shift()) & pos['lat'].eq(pos['lat'].shift())
            & pos['lon'].eq(pos['lon'].shift()))
    pos = pos[~same].reset_index(drop=True)
    new = pos['icao'].ne(pos['icao'].shift()) | (pos['seen_at'].diff() > GAP)
    pos['seg'] = new.cumsum()
    return pos, n_pos


def build_segments(pos):
    X, Y = pos['x'].to_numpy(), pos['y'].to_numpy()
    A, G = pos['alt_baro'].to_numpy(dtype=float), pos['gs'].to_numpy(dtype=float)
    T = (pos['seen_at'] - pd.Timestamp(0, tz='UTC')).dt.total_seconds().to_numpy()
    rec, xy = [], []
    few, short = f'少過 {MIN_POS} 點', f'路徑短過 {MIN_PATH_KM} km'
    drop = {few: 0, short: 0, '瞬移': 0}
    with warnings.catch_warnings():
        warnings.simplefilter('ignore', RuntimeWarning)  # 全段冇高度 → nan
        for seg, idx in pos.groupby('seg', sort=False).indices.items():
            if len(idx) < MIN_POS:
                drop[few] += 1
                continue
            xs, ys = X[idx], Y[idx]
            step = np.hypot(np.diff(xs), np.diff(ys))
            if (step / np.maximum(np.diff(T[idx]), 1) * 3600).max() > MAX_KMH:
                drop['瞬移'] += 1
                continue
            s = np.r_[0, np.cumsum(step)]
            if s[-1] < MIN_PATH_KM:
                drop[short] += 1
                continue
            t = np.linspace(0, s[-1], NPTS)
            xy.append(np.r_[np.interp(t, s, xs), np.interp(t, s, ys)])
            a = A[idx]
            rec.append((seg, idx[0], idx[-1], len(idx), s[-1], T[idx[-1]] - T[idx[0]],
                        np.nanmedian(a[:3]), np.nanmedian(a[-3:]), np.nanmedian(a), np.nanmedian(G[idx])))
    seg = pd.DataFrame(rec, columns=['seg', 'i0', 'i1', 'n', 'path_km', 'dur_s', 'alt_start', 'alt_end',
                                     'alt_med', 'gs_med'])
    P = np.vstack(xy)
    seg[XCOLS] = P[:, :NPTS]
    seg[YCOLS] = P[:, NPTS:]
    seg['icao'] = pos['icao'].to_numpy()[seg['i0']]
    lat, lon = pos['lat'].to_numpy(), pos['lon'].to_numpy()
    seg['lat0'], seg['lon0'] = lat[seg['i0']], lon[seg['i0']]
    seg['lat1'], seg['lon1'] = lat[seg['i1']], lon[seg['i1']]
    seg['t0'] = pd.to_datetime(T[seg['i0']], unit='s', utc=True)
    seg['hour'] = seg['t0'].dt.tz_convert('Asia/Tokyo').dt.hour
    seg['dur_min'] = seg['dur_s'] / 60
    seg['vrate'] = (seg['alt_end'] - seg['alt_start']) / seg['dur_min'].clip(lower=1)
    seg['trend'] = np.select([seg['vrate'] > 300, seg['vrate'] < -300], ['爬升', '下降'], '平飛')
    cs = (pos.dropna(subset=['flight']).groupby(['seg', 'flight']).size().rename('k').reset_index()
          .sort_values('k').drop_duplicates('seg', keep='last').set_index('seg')['flight'])
    seg['flight'] = seg['seg'].map(cs)
    return seg, drop


# ---------------------------------------------------------------- B. 航線同方向驗證

def attach_routes(seg):
    routes, airports = load_vrs()
    rx = receiver()
    iata = airports['IATA'].where(airports['IATA'].str.len() == 3)
    ap = airports.assign(IATA=iata).dropna(subset=['IATA'])
    ap = ap.assign(is_icao=ap.index.str.fullmatch(r'[A-Z]{4}')).sort_values('is_icao', ascending=False)
    iata_ll = ap.groupby('IATA')[['lat', 'lon']].first()

    seg['cs_norm'] = seg['flight'].map(normalise)
    seg['vrs_codes'] = seg['cs_norm'].map(routes.set_index('Callsign')['AirportCodes'])
    dmap = {c: min_dist_to_route(c.split('-'), airports, rx) for c in seg['vrs_codes'].dropna().unique()}
    seg['vrs_plausible'] = seg['vrs_codes'].map(dmap) <= MAX_KM
    legs = seg['vrs_codes'].str.split('-')
    seg['vrs_single'] = legs.str.len() == 2
    seg['vrs_o'], seg['vrs_d'] = legs.str[0], legs.str[-1]
    seg['vrs_o_iata'], seg['vrs_d_iata'] = seg['vrs_o'].map(iata), seg['vrs_d'].map(iata)
    seg['region'] = seg['vrs_d'].map(region).where(seg['vrs_plausible'])
    seg['route'] = seg['vrs_codes'].where(seg['vrs_plausible'])
    iata_map = iata.dropna().to_dict()
    seg['route_iata'] = legs.map(lambda c: '→'.join(iata_map.get(x, x) for x in c) if isinstance(c, list) else None)

    p = load_passes()
    p = p.assign(f_from=p['from_airport'].str.extract(_IATA_RE, expand=False),
                 f_to=p['to_airport'].str.extract(_IATA_RE, expand=False)).dropna(subset=['f_from', 'f_to'])
    fr = p.sort_values('first_seen').drop_duplicates(['icao', 'flight'], keep='last')
    fr = fr.set_index(['icao', 'flight'])[['f_from', 'f_to']]
    key = pd.MultiIndex.from_arrays([seg['icao'], seg['flight']])
    seg[['fr_o', 'fr_d']] = fr.reindex(key).to_numpy()

    def progress(o_lat, o_lon, d_lat, d_lon):
        toward = (gc_distance_km(seg['lat0'], seg['lon0'], d_lat, d_lon)
                  - gc_distance_km(seg['lat1'], seg['lon1'], d_lat, d_lon))
        away = (gc_distance_km(seg['lat1'], seg['lon1'], o_lat, o_lon)
                - gc_distance_km(seg['lat0'], seg['lon0'], o_lat, o_lon))
        return np.asarray(toward + away, dtype=float)

    single = seg['vrs_single'].fillna(False).astype(bool)
    seg['vrs_prog'] = np.where(single, progress(seg['vrs_o'].map(airports['lat']), seg['vrs_o'].map(airports['lon']),
                                                seg['vrs_d'].map(airports['lat']), seg['vrs_d'].map(airports['lon'])),
                               np.nan)
    seg['fr_prog'] = progress(seg['fr_o'].map(iata_ll['lat']), seg['fr_o'].map(iata_ll['lon']),
                              seg['fr_d'].map(iata_ll['lat']), seg['fr_d'].map(iata_ll['lon']))
    return seg


def judge(prog):
    prog = pd.Series(prog)
    return pd.Series(np.select([prog >= JUDGE_KM, prog <= -JUDGE_KM], ['一致', '相反'], '唔判'),
                     index=prog.index).where(prog.notna())


def direction_summary(seg):
    def rate(mask, col):
        j = judge(seg.loc[mask, col]).value_counts()
        ok, bad = int(j.get('一致', 0)), int(j.get('相反', 0))
        return {'一致': ok, '相反': bad, '唔判': int(j.get('唔判', 0)),
                '一致率': round(ok / (ok + bad), 4) if ok + bad else None}

    both = seg['vrs_prog'].notna() & seg['fr_prog'].notna() & seg['vrs_plausible']
    same = both & (seg['vrs_o_iata'] == seg['fr_o']) & (seg['vrs_d_iata'] == seg['fr_d'])
    rev = both & (seg['vrs_o_iata'] == seg['fr_d']) & (seg['vrs_d_iata'] == seg['fr_o'])
    other = both & ~same & ~rev
    return {
        'VRS（合理）': rate(seg['vrs_plausible'] & seg['vrs_prog'].notna(), 'vrs_prog'),
        'VRS（離接收機 > 400 km）': rate(~seg['vrs_plausible'] & seg['vrs_prog'].notna(), 'vrs_prog'),
        'FR24 舊快照': rate(seg['fr_prog'].notna(), 'fr_prog'),
        '兩邊同一條航線': rate(same, 'vrs_prog'),
        '兩邊方向倒轉：VRS': rate(rev, 'vrs_prog'),
        '兩邊方向倒轉：FR24': rate(rev, 'fr_prog'),
        '兩邊唔同航線：VRS': rate(other, 'vrs_prog'),
        '兩邊唔同航線：FR24': rate(other, 'fr_prog'),
    }


# ---------------------------------------------------------------- C. 聚類

def purity(clusters, labels):
    m = (clusters >= 0) & pd.notna(labels)
    ct = pd.crosstab(clusters[m], labels[m])
    return float(ct.max(axis=1).sum() / ct.to_numpy().sum())


def ami(clusters, labels):
    m = (clusters >= 0) & pd.notna(labels)
    return float(adjusted_mutual_info_score(labels[m], clusters[m]))


def cluster(seg):
    F = seg[XCOLS + YCOLS].to_numpy()
    pca = PCA(n_components=6, random_state=SEED).fit(F)
    Z = pca.transform(F)
    rng = np.random.default_rng(SEED)
    sidx = np.sort(rng.choice(len(F), size=min(SAMPLE, len(F)), replace=False))
    sens = []
    for method, mcs, ms in (('eom', 60, 10), ('eom', 30, 5), ('leaf', 120, 20)):
        lab = HDBSCAN(min_cluster_size=mcs, min_samples=ms, cluster_selection_method=method).fit(Z[sidx]).labels_
        core_ = lab >= 0
        sens.append({'method': method, 'min_cluster_size': mcs, 'min_samples': ms, 'clusters': int(lab.max() + 1),
                     'noise': float(1 - core_.mean()),
                     'largest_share': float(pd.Series(lab[core_]).value_counts().iloc[0] / len(lab))})
        if (method, mcs, ms) == ('eom', 30, 5):
            lab_h = lab
    k = int(lab_h.max() + 1)
    lab_k = KMeans(n_clusters=k, n_init=4, random_state=SEED).fit_predict(Z[sidx])
    s = seg.iloc[sidx]
    reg, rte = s['region'].to_numpy(dtype=object), s['route'].to_numpy(dtype=object)
    core = lab_h >= 0
    stats = {
        'pca_variance_6': float(pca.explained_variance_ratio_.sum()),
        'sample': int(len(sidx)), 'hdbscan_clusters': k, 'hdbscan_noise': float((~core).mean()),
        'purity_region': {'HDBSCAN': purity(lab_h, reg), 'KMeans': purity(lab_k, reg),
                          'KMeans（同 HDBSCAN 非 noise 段）': purity(np.where(core, lab_k, -1), reg)},
        'ami_region': {'HDBSCAN': ami(lab_h, reg), 'KMeans': ami(lab_k, reg),
                       'KMeans（同 HDBSCAN 非 noise 段）': ami(np.where(core, lab_k, -1), reg)},
        'purity_route': {'HDBSCAN': purity(lab_h, rte), 'KMeans': purity(lab_k, rte),
                         'KMeans（同 HDBSCAN 非 noise 段）': purity(np.where(core, lab_k, -1), rte)},
        'ami_route': {'HDBSCAN': ami(lab_h, rte), 'KMeans': ami(lab_k, rte),
                      'KMeans（同 HDBSCAN 非 noise 段）': ami(np.where(core, lab_k, -1), rte)},
        'hdbscan_sensitivity': sens,
    }
    s = s.assign(cluster=lab_h)
    rows = []
    sizes = s.loc[core, 'cluster'].value_counts()
    for rank, (c, n) in enumerate(sizes.items(), 1):
        g = s[s['cluster'] == c]
        rg, rt = g['region'].dropna(), g['route_iata'].where(g['vrs_plausible']).dropna()
        rows.append({'rank': rank, 'cluster': int(c), 'n': int(n), 'share': n / len(s),
                     'labelled': int(len(rg)),
                     'top_region': rg.value_counts().index[0] if len(rg) else None,
                     'top_region_share': float(rg.value_counts(normalize=True).iloc[0]) if len(rg) else None,
                     'top_route': rt.value_counts().index[0] if len(rt) else None,
                     'top_route_share': float(rt.value_counts(normalize=True).iloc[0]) if len(rt) else None,
                     'alt_start_ft': float(g['alt_start'].median()), 'alt_end_ft': float(g['alt_end'].median()),
                     'trend': g['trend'].value_counts().index[0]})
    return Z, s, pd.DataFrame(rows), stats


# ---------------------------------------------------------------- D. 分類

def classify(seg, Z, k):
    m = seg['region'].notna().to_numpy()
    lab = seg[m]
    counts = lab['region'].value_counts(normalize=True)
    small = counts[counts < 0.01].index
    y = lab['region'].where(~lab['region'].isin(small), '其他').to_numpy(dtype=object)
    feats = XCOLS + YCOLS + ['alt_start', 'alt_end', 'alt_med', 'vrate', 'gs_med', 'dur_min', 'hour']
    X = lab[feats].to_numpy(dtype=float)
    Zl = Z[m]
    groups = lab['icao'].to_numpy()
    pred = {k_: np.empty(len(y), dtype=object) for k_ in ('Gradient boosting', 'KMeans cluster 多數', '全體多數')}
    for tr, te in GroupKFold(n_splits=5).split(X, y, groups):
        clf = HistGradientBoostingClassifier(max_iter=300, learning_rate=0.1, early_stopping=True,
                                             random_state=SEED)
        clf.fit(X[tr], y[tr])
        pred['Gradient boosting'][te] = clf.predict(X[te])
        major = pd.Series(y[tr]).value_counts().index[0]
        km = KMeans(n_clusters=k, n_init=2, random_state=SEED).fit(Zl[tr])
        cm = pd.Series(y[tr]).groupby(km.labels_).agg(lambda v: v.value_counts().index[0])
        pred['KMeans cluster 多數'][te] = cm.reindex(km.predict(Zl[te])).fillna(major).to_numpy()
        pred['全體多數'][te] = major
    metrics = {name: {'accuracy': float(accuracy_score(y, p)), 'macro_f1': float(f1_score(y, p, average='macro')),
                      'balanced_accuracy': float(balanced_accuracy_score(y, p))} for name, p in pred.items()}
    order = list(pd.Series(y).value_counts().index)
    cmat = confusion_matrix(y, pred['Gradient boosting'], labels=order)
    return metrics, order, cmat, {'n': int(len(y)), 'aircraft': int(lab['icao'].nunique()),
                                  'class_share': pd.Series(y).value_counts(normalize=True).round(4).to_dict()}


# ---------------------------------------------------------------- 圖

def charts(pos, seg, s, ctab, stats, metrics, order, cmat, span):
    plt = setup_matplotlib()
    from matplotlib.colors import LinearSegmentedColormap
    cmap = LinearSegmentedColormap.from_list('seq', [SEQ[k] for k in sorted(SEQ)])
    paths = []
    lim = float(np.ceil(np.percentile(np.abs(seg[XCOLS + YCOLS].to_numpy()), 99) / 50) * 50)

    # 1. 定位點密度
    fig, ax = plt.subplots(figsize=(6.4, 6.0))
    hb = ax.hexbin(pos['x'], pos['y'], gridsize=110, bins='log', cmap=cmap, mincnt=1,
                   extent=(-lim, lim, -lim, lim), linewidths=0)
    ax.plot(0, 0, marker='+', color=INK, markersize=9, mew=1.5)
    ax.set_aspect('equal')
    ax.set_xlim(-lim, lim)
    ax.set_ylim(-lim, lim)
    ax.set_xlabel('東（km）')
    ax.set_ylabel('北（km）')
    ax.grid(False)
    ax.set_title('新鮮定位點密度（相對接收機）')
    cb = fig.colorbar(hb, ax=ax, shrink=0.75, pad=0.02)
    cb.set_label('定位點數（對數色階）', color=INK2)
    cb.outline.set_visible(False)
    note(ax, f'{len(pos):,} 個定位點（seen_pos ≤ {FRESH_S} 秒），{span}；+ = 接收機。', y=-0.1)
    paths.append(save_fig(fig, TOPIC, '1_position_density'))

    # 2. 最大 12 個 cluster 嘅流向（small multiples）
    top = ctab.head(12)
    fig, axes = plt.subplots(3, 4, figsize=(11, 9.2), sharex=True, sharey=True)
    for ax, (_, r) in zip(axes.flat, top.iterrows()):
        g = s[s['cluster'] == r['cluster']]
        sub = g.sample(min(150, len(g)), random_state=SEED)
        for _, t in sub.iterrows():
            ax.plot(t[XCOLS].to_numpy(dtype=float), t[YCOLS].to_numpy(dtype=float), color=SEQ[250],
                    linewidth=0.6, alpha=0.35)
        mx, my = g[XCOLS].median().to_numpy(), g[YCOLS].median().to_numpy()
        ax.plot(mx, my, color=SERIES[0], linewidth=2)
        ax.annotate('', xy=(mx[-1], my[-1]), xytext=(mx[-2], my[-2]),
                    arrowprops=dict(arrowstyle='-|>', color=SERIES[0], lw=2, mutation_scale=14))
        ax.plot(0, 0, marker='+', color=INK, markersize=7, mew=1.2)
        ax.set_aspect('equal')
        ax.set_xlim(-lim, lim)
        ax.set_ylim(-lim, lim)
        if r['labelled'] >= 20:
            name = '東京' if r['top_region'].startswith('東京') else r['top_region']
            reg = f'{name} {r["top_region_share"]:.0%}・最多 {r["top_route"]}'
        else:
            reg = '冇航線資料'
        ax.set_title(f'#{r["rank"]}  佔 {r["share"]:.1%}・{r["trend"]} '
                     f'{r["alt_start_ft"] / 1000:.0f}→{r["alt_end_ft"] / 1000:.0f} 千呎\n{reg}',
                     fontsize=8.5, loc='left')
    for ax in axes.flat[len(top):]:
        ax.set_visible(False)
    fig.suptitle(f'最大 12 個航跡 cluster（HDBSCAN，共 {stats["sample"]:,} 段；+ = 接收機，單位 km）',
                 x=0.02, ha='left', fontsize=12, fontweight='semibold', color=INK)
    fig.tight_layout()
    paths.append(save_fig(fig, TOPIC, '2_top_clusters', ctab))

    # 3. 目的地分類：模型 vs baseline（兩個指標分開兩格，唔用雙軸）
    mdf = pd.DataFrame(metrics).T
    fig, axes = plt.subplots(1, 2, figsize=(9, 2.6), sharey=True)
    for ax, col, title in zip(axes, ['accuracy', 'macro_f1'], ['準確率', 'macro F1']):
        v = mdf[col].sort_values()
        ax.barh(v.index, v.to_numpy(), height=0.55,
                color=[SERIES[0] if i == 'Gradient boosting' else MUTED for i in v.index])
        for y_, val in enumerate(v.to_numpy()):
            ax.text(val + 0.01, y_, f'{val:.2f}', va='center', fontsize=8.5, color=INK)
        ax.set_xlim(0, 1.1)
        ax.set_title(title, fontsize=10.5)
        ax.grid(axis='y', visible=False)
    fig.suptitle('由本地航跡估目的地區域（GroupKFold 按機，留一批機出嚟測）', x=0.02, ha='left',
                 fontsize=12, fontweight='semibold', color=INK)
    fig.tight_layout()
    paths.append(save_fig(fig, TOPIC, '3_destination_classifier', mdf.reset_index(names='method')))

    # 4. 混淆矩陣（按真實類別歸一）
    rown = cmat / cmat.sum(axis=1, keepdims=True)
    fig, ax = plt.subplots(figsize=(7.6, 6.4))
    ax.imshow(np.ma.masked_less(rown, 0.005), cmap=cmap, vmin=0, vmax=1)  # 0% 留白
    for i in range(len(order)):
        for j in range(len(order)):
            if rown[i, j] >= 0.005:
                ax.text(j, i, f'{rown[i, j]:.0%}', ha='center', va='center', fontsize=8,
                        color='white' if rown[i, j] > 0.55 else INK)
    ax.set_xticks(range(len(order)), order, rotation=40, ha='right')
    ax.set_yticks(range(len(order)), order)
    ax.set_xlabel('模型估')
    ax.set_ylabel('VRS 航線嘅目的地')
    ax.grid(False)
    ax.set_title('目的地區域：每行係真實類別，格仔係佔該類嘅 %')
    paths.append(save_fig(fig, TOPIC, '4_confusion',
                          pd.DataFrame(cmat, index=order, columns=order).reset_index(names='true')))
    return paths


def main():
    pos, n_pos = fresh_positions()
    seg, drop = build_segments(pos)
    seg = attach_routes(seg)
    direction = direction_summary(seg)
    Z, s, ctab, stats = cluster(seg)
    metrics, order, cmat, cls_info = classify(seg, Z, stats['hdbscan_clusters'])
    t = pos['seen_at'].dt.tz_convert('Asia/Tokyo')
    span = f'{t.min():%Y-%m-%d} 至 {t.max():%m-%d}（JST）'
    summary = {
        'positions_with_latlon': int(n_pos), 'fresh_positions': int(len(pos)),
        'segments_raw': int(pos['seg'].nunique()), 'segments_kept': int(len(seg)), 'dropped': drop,
        'segments_with_callsign': float(seg['flight'].notna().mean()),
        'segments_with_vrs_plausible': float(seg['vrs_plausible'].mean()),
        'segments_with_fr24': float(seg['fr_o'].notna().mean()),
        'trend_share': seg['trend'].value_counts(normalize=True).round(3).to_dict(),
        'direction_check': direction,
        'clustering': stats,
        'top_clusters': ctab.head(12).round(3).to_dict('records'),
        'classifier': {'info': cls_info, 'metrics': metrics},
        'span': span,
    }
    paths = charts(pos, seg, s, ctab, stats, metrics, order, cmat, span)
    # 絕對經緯度唔寫出去，只留相對 km
    seg.drop(columns=['lat0', 'lon0', 'lat1', 'lon1']).to_parquet(OUT / 'track_segments.parquet', index=False)
    write_json('tracks_metrics.json', summary)
    print(json.dumps(summary, ensure_ascii=False, indent=1, default=str))
    for p in paths:
        print(p)


if __name__ == '__main__':
    main()
