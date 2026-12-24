import json
import re
from datetime import datetime, timedelta, timezone

from db import connect, dict_cursor, column_set
from vrs_lookup import CLONE_DIR, aircraft_row, operator_name
from vrs_routes import normalise_callsign

OPERATOR_RULES = [
    (r'^ANA', 'All Nippon Airways', '日本'),
    (r'^JAL', 'Japan Airlines', '日本'),
    (r'^SKY', 'Skymark Airlines', '日本'),
    (r'^AAR', 'Asiana Airlines', '韓國'),
    (r'^KAL', 'Korean Air', '韓國'),
    (r'^CPA', 'Cathay Pacific', '香港'),
    (r'^HKE', 'Hong Kong Express', '香港'),
    (r'^CRK', 'Hong Kong Airlines', '香港'),
    (r'^AIC', 'Air India', '印度'),
    (r'^DAL', 'Delta Air Lines', '美國'),
    (r'^AAL', 'American Airlines', '美國'),
    (r'^UPS', 'UPS Airlines', '美國'),
    (r'^ITY', 'ITA Airways', '意大利'),
]


def infer_operator(flight):
    if not flight:
        return None, None
    flight = flight.strip().upper()
    for pattern, operator, country in OPERATOR_RULES:
        if re.match(pattern, flight):
            return operator, country
    return None, None


conn = connect()
cur = dict_cursor(conn)

columns = column_set(conn, 'aircraft_registry_cache')
if 'operator' not in columns:
    cur.execute("ALTER TABLE aircraft_registry_cache ADD COLUMN operator VARCHAR(255)")
if 'operator_country' not in columns:
    cur.execute("ALTER TABLE aircraft_registry_cache ADD COLUMN operator_country VARCHAR(64)")

# 淨係攞 operator 或 operator_country 仲係空嘅機（browser backfill 會寫 operator
# 但唔寫 operator_country，所以兩個欄位都要檢查，唔可以淨睇 operator）。
# 以前全表攞晒再每分鐘重寫 1000+ 行一樣嘅值，個大 transaction 鎖住
# aircraft_registry_cache，搞到 build_passes 成日 lock wait timeout、
# 成個 step 又撞 ingest_pipeline 嘅 60 秒上限。
# 淨係睇最近 24 小時見過嘅機：新機下一分鐘就補到；成 30 日 raw 每分鐘掃一次要成秒半，
# 而 24 小時外嘅機每分鐘重試都係推唔到（前綴規則冇變），架機再出現自然會返入範圍。
since = (datetime.now(timezone.utc) - timedelta(hours=24)).isoformat(timespec='microseconds')
cur.execute(
    '''
    SELECT s.icao, COALESCE(MAX(s.flight), '') AS flight,
           COALESCE(MAX(c.operator), '') AS operator,
           COALESCE(MAX(c.operator_country), '') AS operator_country
    FROM sightings_raw s
    LEFT JOIN aircraft_registry_cache c ON c.icao = s.icao
    WHERE s.seen_at >= %s
    GROUP BY s.icao
    HAVING COALESCE(MAX(c.operator), '') = ''
        OR COALESCE(MAX(c.operator_country), '') = ''
    ORDER BY s.icao
    ''',
    (since,),
)
rows = cur.fetchall()

# callsign 代號 → 航空公司名（callsign_operators，`manage.py import_vrs_routes` 每日重建）。
# FR24 查唔到之後，上面 13 條寫死規則以外嘅公司靠呢張表補；揀名規則睇 vrs_lookup.py。
# 表未建（未 migrate）就當冇，照用寫死規則。
operator_table = {}
cur.execute("SHOW TABLES LIKE 'callsign_operators'")
if cur.fetchone():
    cur.execute('SELECT designator, name, source FROM callsign_operators')
    operator_table = {r['designator']: (r['name'], r['source']) for r in cur.fetchall()}
cur.execute("SHOW TABLES LIKE 'callsign_routes'")
has_routes_table = cur.fetchone() is not None


def has_route(flight):
    key = normalise_callsign(flight)
    if not key or not has_routes_table:
        return False
    cur.execute('SELECT 1 AS hit FROM callsign_routes WHERE callsign = %s', (key,))
    return cur.fetchone() is not None


now = datetime.now(timezone.utc).isoformat()
updated = 0
for r in rows:
    icao = r['icao']
    flight = (r['flight'] or '').strip()
    operator, op_country = infer_operator(flight)
    if operator is None and not r['operator'] and operator_table:
        operator, _ = operator_name(operator_table, flight, has_route(flight),
                                    aircraft_row(CLONE_DIR, icao))
    if operator is None:
        continue
    # 冇嘢可以補就唔好寫：已經有 operator、今次又冇國家可以加嘅機，每分鐘都會返嚟呢度
    if r['operator'] and (r['operator_country'] or not op_country):
        continue

    cur.execute('SELECT country FROM aircraft_registry_cache WHERE icao = %s', (icao,))
    existing = cur.fetchone()
    existing_country = existing['country'] if existing else None

    cur.execute(
        '''
        INSERT INTO aircraft_registry_cache (icao, registration, country, lookup_source, last_lookup_at, operator, operator_country)
        VALUES (%s, NULL, %s, 'operator-infer', %s, %s, %s) AS new
        ON DUPLICATE KEY UPDATE
          -- 現有值優先：browser backfill 嘅 operator 係權威來源，
          -- prefix infer 淨係准補空位，唔准覆寫
          operator = COALESCE(NULLIF(aircraft_registry_cache.operator, ''), new.operator),
          operator_country = COALESCE(NULLIF(aircraft_registry_cache.operator_country, ''), new.operator_country),
          country = CASE
            WHEN new.operator_country IN ('香港') THEN new.operator_country
            ELSE COALESCE(aircraft_registry_cache.country, new.country)
          END,
          last_lookup_at = new.last_lookup_at
        ''',
        (icao, existing_country or op_country or '未知', now, operator, op_country)
    )
    updated += 1

conn.commit()
conn.close()
print(json.dumps({'updated': updated, 'at': now}, ensure_ascii=False))
