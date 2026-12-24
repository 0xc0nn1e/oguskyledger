import json
from datetime import datetime, timedelta, timezone

from country_names import resolve
from db import connect, dict_cursor
from vrs_lookup import CLONE_DIR, aircraft_row

PREFIX_COUNTRY = [
    ((0x71C000, 0x71CFFF), 'HL-', '韓國'),
    ((0x71BE00, 0x71BFFF), 'HL-', '韓國'),
    ((0x840000, 0x87FFFF), 'JA-', '日本'),
    ((0x780000, 0x7BFFFF), 'B-', '中國'),
    ((0x800000, 0x83FFFF), 'VT-', '印度'),
    ((0xA00000, 0xAFFFFF), 'N-', '美國'),
    ((0x4CA000, 0x4CAFFF), 'EI-', '愛爾蘭'),
]


def infer_from_icao(icao):
    try:
        value = int(icao, 16)
    except Exception:
        return None, None, 'invalid'

    for (start, end), reg_prefix, country in PREFIX_COUNTRY:
        if start <= value <= end:
            return None, country, f'icao-prefix:{reg_prefix}'
    return None, '未知', 'icao-prefix:unknown'


conn = connect()
cur = dict_cursor(conn)

# 淨係睇最近 24 小時見過嘅機：新機喺佢第一輪 pipeline 就會補到 registry row，
# 唔使每分鐘掃成 30 日 raw
since = (datetime.now(timezone.utc) - timedelta(hours=24)).isoformat(timespec='microseconds')
cur.execute(
    '''
    SELECT DISTINCT s.icao
    FROM sightings_raw s
    LEFT JOIN aircraft_registry_cache c ON c.icao = s.icao
    WHERE c.icao IS NULL AND s.seen_at >= %s
    ORDER BY s.icao
    ''',
    (since,),
)
missing = [r['icao'] for r in cur.fetchall()]

now = datetime.now(timezone.utc).isoformat()
added = 0
vrs_filled = 0
for icao in missing:
    registration, country, source = infer_from_icao(icao)
    # VRS standing-data（CC0，本機 clone）有呢架機就即刻有登記同機型，唔使等 browser backfill；
    # 接收機資料庫冇嘅新機（例如新交付嘅 HK Express）淨係靠呢度先有登記。
    aircraft_type = None
    vrs = aircraft_row(CLONE_DIR, icao)
    if vrs and vrs['registration']:
        registration, aircraft_type, source = vrs['registration'], vrs['model'], 'vrs-aircraft'
        # 有登記先至信得過個位址：未知就用位址區段補國家，B-HXX 呢類就照登記號寫香港
        country = resolve(icao, registration, existing=country)
        vrs_filled += 1
    # 撞正其他 job 啱啱寫咗同一架機：現有值優先，唔好用 NULL 冚走人哋補到嘅登記
    cur.execute(
        '''
        INSERT INTO aircraft_registry_cache
          (icao, registration, country, aircraft_type, lookup_source, last_lookup_at)
        VALUES (%s, %s, %s, %s, %s, %s) AS new
        ON DUPLICATE KEY UPDATE
          registration = COALESCE(NULLIF(aircraft_registry_cache.registration, ''), new.registration),
          country = COALESCE(NULLIF(aircraft_registry_cache.country, ''), new.country),
          aircraft_type = COALESCE(NULLIF(aircraft_registry_cache.aircraft_type, ''), new.aircraft_type)
        ''',
        (icao, registration, country, aircraft_type, source, now)
    )
    added += 1

# registry 有 row 但仲未有登記嘅機（最近 24 小時見過）：VRS 每日更新，遲啲可能有，逐架再查。
# 一架機一個細 CSV，每分鐘查幾十架都係毫秒級。
cur.execute(
    '''
    SELECT DISTINCT s.icao, c.country
    FROM sightings_raw s
    JOIN aircraft_registry_cache c ON c.icao = s.icao
    WHERE s.seen_at >= %s AND COALESCE(c.registration, '') = ''
    ORDER BY s.icao
    ''',
    (since,),
)
for icao, old_country in [(r['icao'], r['country']) for r in cur.fetchall()]:
    if icao in missing:
        continue
    vrs = aircraft_row(CLONE_DIR, icao)
    if not vrs:
        continue
    if vrs['registration']:
        cur.execute(
            '''
            UPDATE aircraft_registry_cache
            SET registration = %s,
                country = %s,
                aircraft_type = COALESCE(NULLIF(aircraft_type, ''), %s),
                lookup_source = 'vrs-aircraft',
                last_lookup_at = %s
            WHERE icao = %s AND COALESCE(registration, '') = ''
            ''',
            (vrs['registration'], resolve(icao, vrs['registration'], existing=old_country),
             vrs['model'], now, icao),
        )
        vrs_filled += cur.rowcount
    elif vrs['model']:
        # VRS 冇登記但有機型（軍機多數係咁）：淨係補機型。已經有機型就 0 行，唔會每分鐘重寫
        cur.execute(
            "UPDATE aircraft_registry_cache SET aircraft_type = %s "
            "WHERE icao = %s AND COALESCE(aircraft_type, '') = ''",
            (vrs['model'], icao),
        )
        vrs_filled += cur.rowcount

conn.commit()
conn.close()
print(json.dumps({'enriched': added, 'vrs_filled': vrs_filled, 'at': now}, ensure_ascii=False))
