import json
from datetime import datetime, timezone

from db import connect

REG_DATA = {
    '71c010': ('HL8010', '韓國'),
    '71bf34': ('HL7734', '韓國'),
    '78195c': ('B-20EU', '中國'),
    '845dee': ('JA114A', '日本'),
    '84b794': ('JA213A', '日本'),
    '8514b4': ('JA321J', '日本'),
    '851bfe': ('JA342J', '日本'),
    '851c64': ('JA345J', '日本'),
    '861e70': ('JA611A', '日本'),
    '861f22': ('JA616J', '日本'),
    '868094': ('JA73AN', '日本'),
    '8681b6': ('JA73NQ', '日本'),
}


def fill_missing(conn):
    updated = 0
    with conn.cursor() as cur:
        for icao, (reg, country) in REG_DATA.items():
            # 舊固定名單每分鐘寫一次假查詢時間。只清返呢個來源嘅時間，
            # 真正補資料留下嘅來源同時間要保留。
            cur.execute(
                '''
                INSERT INTO aircraft_registry_cache
                    (icao, registration, country, lookup_source, last_lookup_at)
                VALUES (%s, %s, %s, '固定登記名單', '') AS new
                ON DUPLICATE KEY UPDATE
                  registration = IF(NULLIF(TRIM(aircraft_registry_cache.registration), '') IS NULL,
                                    new.registration, aircraft_registry_cache.registration),
                  country = IF(NULLIF(TRIM(aircraft_registry_cache.country), '') IS NULL,
                               new.country, aircraft_registry_cache.country),
                  last_lookup_at = IF(aircraft_registry_cache.lookup_source = 'tar1090-browser',
                                      '', aircraft_registry_cache.last_lookup_at),
                  lookup_source = IF(aircraft_registry_cache.lookup_source = 'tar1090-browser',
                                     new.lookup_source, aircraft_registry_cache.lookup_source)
                ''',
                (icao, reg, country),
            )
            updated += int(cur.rowcount > 0)
    conn.commit()
    return updated


if __name__ == '__main__':
    with connect() as conn:
        updated = fill_missing(conn)
    print(json.dumps({'updated': updated, 'source': '固定登記名單',
                      'at': datetime.now(timezone.utc).isoformat()}, ensure_ascii=False))
