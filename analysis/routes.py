"""方向 3a：用 VRS standing-data（CC0）補航線，同 FR24 舊航線對答案。

- callsign 照 VRS README 正規化：航空公司碼 + 班次號（去走前導零）。
- VRS 機場用 ICAO 碼，經 airports 表轉 IATA，同 passes 嘅「城市 (IATA)」比較。
- 合理性：接收機到該航線（每段大圓）嘅最短距離 > 400 km 就當唔合理（我哋收唔到咁遠）。
- 輸出 data/analysis/routes_vrs.parquet（每個 pass 一行）。只寫分析檔，唔寫 DB。
"""

import json
import re

import numpy as np
import pandas as pd

from common import (EXTERNAL, INK, OUT, SERIES, load_passes, note, receiver, save_fig,
                    setup_matplotlib, write_json)

TOPIC = 'routes'
VRS = EXTERNAL / 'vrs'
MAX_KM = 400
_CS_RE = re.compile(r'^([A-Z]{2,3}|[A-Z][0-9]|[0-9][A-Z])(\d[A-Z0-9]*)$')
_NUM_RE = re.compile(r'^(\d{1,4}|\d{1,3}[A-Z]|\d{1,2}[A-Z]{2}|\d[A-Z]{2})$')
_IATA_RE = re.compile(r'\(([A-Z0-9]{3})\)')
R_EARTH = 6371.0


def normalise(cs):
    if not isinstance(cs, str):
        return None
    m = _CS_RE.match(cs.strip().upper())
    if not m:
        return None
    code, num = m.groups()
    num = num.lstrip('0')
    if not num or num.isalpha():
        num = '0' + num
    return code + num if _NUM_RE.match(num) else None


def load_vrs():
    routes = pd.concat([pd.read_csv(f, dtype=str, encoding='utf-8-sig')
                        for f in (VRS / 'routes' / 'schema-01').glob('*/*.csv')], ignore_index=True)
    airports = pd.concat([pd.read_csv(f, dtype=str, encoding='utf-8-sig')
                          for f in (VRS / 'airports' / 'schema-01').glob('*/*.csv')], ignore_index=True)
    airports['lat'] = pd.to_numeric(airports['Latitude'], errors='coerce')
    airports['lon'] = pd.to_numeric(airports['Longitude'], errors='coerce')
    return routes.drop_duplicates('Callsign'), airports.drop_duplicates('Code').set_index('Code')


def min_dist_to_route(codes, airports, rx):
    """接收機到航線（每段大圓）最短距離（km）。"""
    lat0, lon0 = np.radians(rx[0]), np.radians(rx[1])
    best = np.inf
    for a, b in zip(codes[:-1], codes[1:]):
        if a not in airports.index or b not in airports.index:
            continue
        la1, lo1 = np.radians(airports.at[a, 'lat']), np.radians(airports.at[a, 'lon'])
        la2, lo2 = np.radians(airports.at[b, 'lat']), np.radians(airports.at[b, 'lon'])
        if np.isnan([la1, lo1, la2, lo2]).any():
            continue

        def dist(p1, l1, p2, l2):
            h = np.sin((p2 - p1) / 2) ** 2 + np.cos(p1) * np.cos(p2) * np.sin((l2 - l1) / 2) ** 2
            return 2 * np.arcsin(np.sqrt(min(1.0, h)))

        def bearing(p1, l1, p2, l2):
            return np.arctan2(np.sin(l2 - l1) * np.cos(p2),
                              np.cos(p1) * np.sin(p2) - np.sin(p1) * np.cos(p2) * np.cos(l2 - l1))

        d13, d12 = dist(la1, lo1, lat0, lon0), dist(la1, lo1, la2, lo2)
        dtheta = bearing(la1, lo1, lat0, lon0) - bearing(la1, lo1, la2, lo2)
        xt = np.arcsin(np.sin(d13) * np.sin(dtheta))
        at = np.arccos(np.clip(np.cos(d13) / max(np.cos(xt), 1e-12), -1, 1))
        if np.cos(dtheta) < 0 or at > d12:   # 最近點喺航段外：用兩端
            d = min(d13, dist(la2, lo2, lat0, lon0))
        else:
            d = abs(xt)
        best = min(best, d * R_EARTH)
    return best


def main():
    p = load_passes()
    routes, airports = load_vrs()
    rx = receiver()
    iata = airports['IATA'].dropna()
    iata = iata[iata.str.len() == 3]

    p['cs_norm'] = p['flight'].map(normalise)
    r = routes.set_index('Callsign')['AirportCodes']
    p['vrs_codes'] = p['cs_norm'].map(r)

    # 每條航線只計一次距離
    uniq = p['vrs_codes'].dropna().unique()
    dmap = {c: min_dist_to_route(c.split('-'), airports, rx) for c in uniq}
    p['vrs_min_km'] = p['vrs_codes'].map(dmap)
    p['vrs_plausible'] = p['vrs_min_km'] <= MAX_KM
    legs = p['vrs_codes'].str.split('-')
    p['vrs_from'] = legs.str[0].map(iata)
    p['vrs_to'] = legs.str[-1].map(iata)
    p['vrs_iata_seq'] = legs.map(lambda c: [iata.get(x) for x in c] if isinstance(c, list) else None)

    p['fr24_from'] = p['from_airport'].str.extract(_IATA_RE, expand=False)
    p['fr24_to'] = p['to_airport'].str.extract(_IATA_RE, expand=False)

    def agree(row):
        seq = row['vrs_iata_seq']
        if not isinstance(seq, list) or pd.isna(row['fr24_from']) or pd.isna(row['fr24_to']):
            return None
        pairs = set(zip(seq[:-1], seq[1:]))
        if (row['fr24_from'], row['fr24_to']) in pairs:
            return 'match'
        if row['fr24_from'] in seq or row['fr24_to'] in seq:
            return 'partial'
        return 'mismatch'

    both = p[p['vrs_codes'].notna() & p['fr24_from'].notna() & p['fr24_to'].notna()]
    p.loc[both.index, 'agree'] = both.apply(agree, axis=1)

    has_cs = p['flight'].notna()
    month = p['first_seen'].dt.tz_convert('Asia/Tokyo').dt.strftime('%Y-%m')
    cov = pd.DataFrame({
        'FR24（舊快照）': (p['fr24_from'].notna() & p['fr24_to'].notna()).groupby(month).mean(),
        'VRS（合理航線）': (p['vrs_plausible'] & p['vrs_codes'].notna()).groupby(month).mean(),
    })
    out = p[['pass_id', 'icao', 'flight', 'cs_norm', 'vrs_codes', 'vrs_from', 'vrs_to', 'vrs_min_km',
             'vrs_plausible', 'fr24_from', 'fr24_to', 'agree']]
    out.to_parquet(OUT / 'routes_vrs.parquet', index=False)

    ag = p['agree'].value_counts()
    ag_pl = p.loc[p['vrs_plausible'] == True, 'agree'].value_counts()  # noqa: E712
    summary = {
        'vrs_routes': int(len(routes)), 'vrs_airports': int(len(airports)),
        'passes_with_callsign': int(has_cs.sum()),
        'callsign_normalised': float(p.loc[has_cs, 'cs_norm'].notna().mean()),
        'vrs_found': float(p.loc[has_cs, 'vrs_codes'].notna().mean()),
        'vrs_found_and_plausible': float((p.loc[has_cs, 'vrs_codes'].notna()
                                          & p.loc[has_cs, 'vrs_plausible']).mean()),
        'implausible_share_of_found': float(1 - p.loc[p['vrs_codes'].notna(), 'vrs_plausible'].mean()),
        'fr24_route_share': float((p.loc[has_cs, 'fr24_from'].notna() & p.loc[has_cs, 'fr24_to'].notna()).mean()),
        'agreement_vs_fr24_all': {k: int(v) for k, v in ag.items()},
        'agreement_vs_fr24_plausible_only': {k: int(v) for k, v in ag_pl.items()},
        'match_rate_plausible': float(ag_pl.get('match', 0) / ag_pl.sum()) if ag_pl.sum() else None,
        'coverage_by_month': cov.round(3).to_dict('index'),
        'top_missing_airlines': p.loc[has_cs & p['vrs_codes'].isna(), 'flight'].str[:3]
        .value_counts().head(10).to_dict(),
    }

    plt = setup_matplotlib()
    fig, ax = plt.subplots(figsize=(8, 3.4))
    for i, col in enumerate(cov.columns):
        ax.plot(cov.index, cov[col] * 100, color=SERIES[i], marker='o', markersize=4,
                markeredgecolor='white', markeredgewidth=1.2, label=col)
        ax.annotate(f'{cov[col].iloc[-1]:.0%}', xy=(len(cov) - 1, cov[col].iloc[-1] * 100),
                    xytext=(6, 0), textcoords='offset points', va='center', fontsize=8.5, color=INK)
    ax.set_title('有起訖機場嘅 pass 比例（按月）')
    ax.set_ylabel('%')
    ax.set_ylim(0, 100)
    ax.legend(loc='center left', fontsize=8.5)
    mr = summary['match_rate_plausible']
    note(ax, f'VRS = callsign 對 VRS standing-data（CC0），剔走離接收機 > {MAX_KM} km 嘅航線。\n'
             f'同 FR24 都有嘅 pass 起訖完全吻合 {mr:.0%}；唔吻合多數係 FR24 舊快照配錯 callsign'
             '（tracks.py 方向驗證）。', y=-0.16)
    path = save_fig(fig, TOPIC, '1_route_coverage_by_month', cov.reset_index(names='month'))

    write_json('routes_metrics.json', summary)
    print(json.dumps(summary, ensure_ascii=False, indent=1, default=str))
    print(path)


if __name__ == '__main__':
    main()
