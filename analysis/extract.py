"""將 MySQL pass 表同 raw 存檔轉做 parquet，俾其他分析 script 用。

輸出：
- data/analysis/passes.parquet：aircraft_passes LEFT JOIN aircraft_registry_cache
- data/analysis/raw/YYYY-MM.parquet：data/raw-archive/ 每個 UTC 日嘅 raw，raw_json 攤平

只讀存檔（已完結嘅日子），今日未存檔嘅 raw 唔包。每次全部重做（約 1 分鐘）。
唔攞 rr_lat / rr_lon / lastPosition：前兩個係由接收機位置推算出嚟，會洩露接收機位置。
"""

import gzip
import json
import sys
import time

import pandas as pd

from common import PASSES_PATH, RAW_DIR, connect_ro, query_df

sys.path.insert(0, str(PASSES_PATH.parents[2] / 'src'))
from raw_archive import ARCHIVE_DIR, archive_path, archived_days  # noqa: E402

TABLE_COLS = ['id', 'seen_at', 'icao', 'flight', 'category',
              'alt_baro', 'alt_geom', 'gs', 'track', 'lat', 'lon']
RAW_NUM = ['rssi', 'messages', 'seen', 'seen_pos', 'baro_rate', 'geom_rate', 'ias', 'tas',
           'mach', 'mag_heading', 'true_heading', 'roll', 'track_rate', 'oat', 'tat', 'wd', 'ws',
           'nav_qnh', 'nav_altitude_mcp', 'nav_altitude_fms', 'nav_heading',
           'nac_p', 'nac_v', 'nic', 'nic_baro', 'sil', 'gva', 'sda', 'rc', 'version']
RAW_STR = ['type', 'squawk', 'emergency']
KEEP_F64 = {'lat', 'lon', 'seen'}


def extract_passes():
    conn = connect_ro()
    try:
        expected = query_df(conn, 'SELECT COUNT(*) AS n FROM aircraft_passes')['n'].iloc[0]
        df = query_df(conn, """
            SELECT p.pass_id, p.pass_date, p.icao, NULLIF(TRIM(p.flight), '') AS flight,
                   p.operator, p.country, p.category, p.first_seen, p.last_seen, p.samples,
                   p.min_alt_baro, p.max_alt_baro, p.min_gs, p.max_gs,
                   NULLIF(NULLIF(p.from_airport, ''), '—') AS from_airport,
                   NULLIF(NULLIF(p.to_airport, ''), '—') AS to_airport,
                   c.registration, c.aircraft_type, c.operator AS reg_operator, c.operator_country
            FROM aircraft_passes p LEFT JOIN aircraft_registry_cache c ON c.icao = p.icao
        """)
    finally:
        conn.close()
    if len(df) != expected:
        raise SystemExit(f'passes 行數唔啱：{len(df)} vs {expected}')
    for c in ('first_seen', 'last_seen'):
        df[c] = pd.to_datetime(df[c], utc=True, format='ISO8601')
    for c in ('min_alt_baro', 'max_alt_baro', 'min_gs', 'max_gs'):
        df[c] = pd.to_numeric(df[c], errors='coerce')
    PASSES_PATH.parent.mkdir(parents=True, exist_ok=True)
    df.to_parquet(PASSES_PATH, index=False, compression='zstd')
    return len(df)


def read_day(path):
    cols = {c: [] for c in TABLE_COLS + RAW_NUM + RAW_STR + ['ground', 'nav_modes']}
    with gzip.open(path, 'rt', encoding='utf-8') as f:
        for line in f:
            rec = json.loads(line)
            raw = rec.get('raw_json')
            if not isinstance(raw, dict):
                raw = {}
            for c in TABLE_COLS:
                cols[c].append(rec.get(c))
            for c in RAW_NUM:
                v = raw.get(c)
                cols[c].append(v if isinstance(v, (int, float)) and not isinstance(v, bool) else None)
            for c in RAW_STR:
                v = raw.get(c)
                cols[c].append(v.strip() if isinstance(v, str) else None)
            cols['ground'].append(raw.get('alt_baro') == 'ground')
            nm = raw.get('nav_modes')
            cols['nav_modes'].append(','.join(nm) if isinstance(nm, list) else None)
    df = pd.DataFrame(cols)
    df['seen_at'] = pd.to_datetime(df['seen_at'], utc=True, format='ISO8601')
    df['flight'] = df['flight'].str.strip().replace('', None)
    for c in ['alt_baro', 'alt_geom', 'gs', 'track', 'lat', 'lon'] + RAW_NUM:
        df[c] = pd.to_numeric(df[c], errors='coerce').astype('float64' if c in KEEP_F64 else 'float32')
    df['id'] = df['id'].astype('int64')
    return df


def extract_raw():
    RAW_DIR.mkdir(parents=True, exist_ok=True)
    days = sorted(archived_days())
    if not days:
        raise SystemExit(f'{ARCHIVE_DIR} 冇存檔')
    total = 0
    months = {}
    for day in days:
        months.setdefault(day.strftime('%Y-%m'), []).append(day)
    for month, mdays in months.items():
        df = pd.concat([read_day(archive_path(d)) for d in mdays], ignore_index=True)
        df.to_parquet(RAW_DIR / f'{month}.parquet', index=False, compression='zstd')
        total += len(df)
        print(f'  raw {month}: {len(mdays)} 日 {len(df):,} 行')
    return total, days[0], days[-1]


if __name__ == '__main__':
    t = time.monotonic()
    n = extract_passes()
    print(f'passes.parquet：{n:,} 行（同 MySQL COUNT(*) 一致）')
    total, first, last = extract_raw()
    print(f'raw：{total:,} 行，{first} 至 {last}（UTC 日），{time.monotonic() - t:.0f} 秒')
