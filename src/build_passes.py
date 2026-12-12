import json
from datetime import datetime, timedelta, timezone
from pymysql.cursors import SSDictCursor

from db import connect, dict_cursor, column_set
from vrs_routes import normalise_callsign

PASS_GAP_MINUTES = 20
# 平時對近三日，停機超過三日就由最後一筆 pass 接住補。
REBUILD_DAYS = 3
# 多讀一日 raw 接返跨界 pass，已有 pass 更長就由佢嘅 first_seen 開始。
BUFFER_HOURS = 24
UTC = timezone.utc
JST = timezone(timedelta(hours=9))

conn = connect()
cur = dict_cursor(conn)

# 排程同手動補算共用同一把鎖，連線結束（包括中途失敗）會自動釋放。
cur.execute("SELECT GET_LOCK('plane_history.build_passes', 10) AS locked")
if cur.fetchone()['locked'] != 1:
    raise RuntimeError('另一個程序正在建立 pass')

# 自我修復 schema：from/to column + snapshots 表
_pass_cols = column_set(conn, 'aircraft_passes')
if 'from_airport' not in _pass_cols:
    cur.execute('ALTER TABLE aircraft_passes ADD COLUMN from_airport VARCHAR(64)')
if 'to_airport' not in _pass_cols:
    cur.execute('ALTER TABLE aircraft_passes ADD COLUMN to_airport VARCHAR(64)')
cur.execute('''
    CREATE TABLE IF NOT EXISTS aircraft_route_snapshots (
      snapshot_id    INT AUTO_INCREMENT PRIMARY KEY,
      icao           VARCHAR(16) NOT NULL,
      flight         VARCHAR(32) NOT NULL,
      from_airport   VARCHAR(64),
      to_airport     VARCHAR(64),
      observed_at    VARCHAR(40) NOT NULL,
      KEY idx_snap_icao_flight (icao, flight, observed_at)
    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
''')
conn.commit()

# 同一個快照涵蓋 raw、舊 pass 同航線資料。成功先一次過寫入所有改動。
cur.execute('SET TRANSACTION ISOLATION LEVEL REPEATABLE READ')
cur.execute('START TRANSACTION WITH CONSISTENT SNAPSHOT')
cur.execute('SELECT MIN(seen_at) AS oldest FROM sightings_raw')
oldest = cur.fetchone()['oldest']
if oldest is None:
    conn.close()
    print(json.dumps({'passes_built': 0}, ensure_ascii=False))
    raise SystemExit(0)
cur.execute('SELECT MAX(last_seen) AS latest FROM aircraft_passes')
latest = cur.fetchone()['latest']
cutoff = min(datetime.now(UTC) - timedelta(days=REBUILD_DAYS),
             datetime.fromisoformat(latest or oldest))
W = max(cutoff.isoformat(), oldest)
gap = timedelta(minutes=PASS_GAP_MINUTES)
overlap = (datetime.fromisoformat(W) - gap).isoformat()
cur.execute('SELECT * FROM aircraft_passes WHERE last_seen >= %s', (overlap,))
existing = {}
W_SCAN = (datetime.fromisoformat(W) - timedelta(hours=BUFFER_HOURS)).isoformat()
for row in cur.fetchall():
    key = (row['icao'], row['first_seen'])
    if key in existing:
        raise RuntimeError('同一架機有重複 pass 起點，請核對後再補算')
    existing[key] = row
    W_SCAN = min(W_SCAN, row['first_seen'])

# 拎每組 (icao, flight) 最新一條 route snapshot，俾起 pass 嗰陣 lookup 用
cur.execute(
    '''SELECT s.icao, s.flight, s.from_airport, s.to_airport
       FROM aircraft_route_snapshots s
       INNER JOIN (
         SELECT icao, flight, MAX(observed_at) AS latest
         FROM aircraft_route_snapshots
         GROUP BY icao, flight
       ) m ON m.icao = s.icao AND m.flight = s.flight AND m.latest = s.observed_at'''
)
snapshot_map = {(r['icao'], r['flight']): (r['from_airport'], r['to_airport'])
                for r in cur.fetchall()}

# VRS 航線（callsign_routes，`manage.py import_vrs_routes` 每日更新）優先過 FR24 snapshot：
# FR24 snapshot 2026-05 之後冇再更新，而且約四成配錯 callsign（方向倒轉）。
# 表未建（未 migrate）就當冇，照用 snapshot。
vrs_map = {}
cur.execute("SHOW TABLES LIKE 'callsign_routes'")
if cur.fetchone():
    cur.execute('SELECT callsign, from_airport, to_airport FROM callsign_routes')
    vrs_map = {r['callsign']: (r['from_airport'], r['to_airport']) for r in cur.fetchall()}

# 串流讀取，停機後補多日都唔使將所有 raw 放入記憶體。
raw_cursor = conn.cursor(SSDictCursor)
raw_cursor.execute(
    '''
    SELECT
      s.icao,
      s.seen_at,
      COALESCE(s.flight, '') AS flight,
      COALESCE(s.category, '') AS category,
      s.alt_baro,
      s.gs,
      COALESCE(c.operator, '') AS operator,
      COALESCE(c.country, '') AS country
    FROM sightings_raw s
    LEFT JOIN aircraft_registry_cache c ON c.icao = s.icao
    WHERE s.seen_at >= %s
    ORDER BY s.icao ASC, s.seen_at ASC, s.id ASC
    ''',
    (W_SCAN,)
)
passes = []
current = None
last_dt = None

for r in raw_cursor:
    dt = datetime.fromisoformat(r['seen_at'])
    if current is None or r['icao'] != current['icao'] or (dt - last_dt) > gap:
        if current is not None:
            passes.append(current)
        current = {
            'icao': r['icao'],
            'flight': (r['flight'] or '').strip() or None,
            'operator': (r['operator'] or '').strip() or None,
            'country': (r['country'] or '').strip() or None,
            'category': (r['category'] or '').strip() or None,
            'first_seen': r['seen_at'],
            'last_seen': r['seen_at'],
            'samples': 1,
            'min_alt_baro': r['alt_baro'],
            'max_alt_baro': r['alt_baro'],
            'min_gs': r['gs'],
            'max_gs': r['gs'],
        }
    else:
        current['last_seen'] = r['seen_at']
        current['samples'] += 1
        if r['alt_baro'] is not None:
            current['min_alt_baro'] = r['alt_baro'] if current['min_alt_baro'] is None else min(current['min_alt_baro'], r['alt_baro'])
            current['max_alt_baro'] = r['alt_baro'] if current['max_alt_baro'] is None else max(current['max_alt_baro'], r['alt_baro'])
        if r['gs'] is not None:
            current['min_gs'] = r['gs'] if current['min_gs'] is None else min(current['min_gs'], r['gs'])
            current['max_gs'] = r['gs'] if current['max_gs'] is None else max(current['max_gs'], r['gs'])
        if not current['flight'] and r['flight']:
            current['flight'] = r['flight'].strip()
        if not current['operator'] and r['operator']:
            current['operator'] = r['operator'].strip()
        if not current['country'] and r['country']:
            current['country'] = r['country'].strip()
        if not current['category'] and r['category']:
            current['category'] = r['category'].strip()
    last_dt = dt
raw_cursor.close()

if current is not None:
    passes.append(current)

columns = ('pass_date', 'icao', 'flight', 'operator', 'country', 'category',
           'first_seen', 'last_seen', 'samples', 'min_alt_baro', 'max_alt_baro',
           'min_gs', 'max_gs', 'from_airport', 'to_airport')
inserts = []
updates = []
built = 0
for p in passes:
    # 重疊區只用嚟接返跨界 pass。
    if p['last_seen'] < W:
        continue
    p['pass_date'] = datetime.fromisoformat(p['first_seen']).astimezone(JST).strftime('%Y-%m-%d')
    # per-pass from/to：callsign 喺 VRS 有合理航線就用 VRS，冇先用 (icao, flight) 嘅 FR24 snapshot。
    # 冇 callsign 就唔填，唔好亂用 registry 嘅最新一條。
    key = (p['icao'], p['first_seen'])
    p['from_airport'], p['to_airport'] = (
        vrs_map.get(normalise_callsign(p['flight']))
        or snapshot_map.get((p['icao'], p['flight']), (None, None)))
    values = tuple(p[col] for col in columns)
    previous = existing.pop(key, None)
    if previous is None:
        inserts.append(values)
    elif values != tuple(previous[col] for col in columns):
        updates.append((*values, previous['pass_id']))
    built += 1

# 遲到嘅 raw 可能合併兩個舊 pass。只清理有完整 raw 可重算嘅近窗紀錄。
obsolete = []
for row in existing.values():
    if row['last_seen'] >= W:
        if row['first_seen'] < oldest:
            raise RuntimeError('跨越保留邊界嘅 pass 缺少原始觀測，已停止重算')
        obsolete.append((row['pass_id'],))
cur.executemany('DELETE FROM aircraft_passes WHERE pass_id = %s', obsolete)
cur.executemany('UPDATE aircraft_passes SET ' + ', '.join(col + ' = %s' for col in columns)
                + ' WHERE pass_id = %s', updates)
cur.executemany('INSERT INTO aircraft_passes (' + ', '.join(columns) + ') VALUES ('
                + ', '.join(['%s'] * len(columns)) + ')', inserts)
conn.commit()
conn.close()
print(json.dumps({'passes_built': built, 'inserted': len(inserts), 'updated': len(updates),
                  'removed': len(obsolete), 'from': W, 'window_days': REBUILD_DAYS,
                  'gap_minutes': PASS_GAP_MINUTES, 'vrs_routes': len(vrs_map)}, ensure_ascii=False))
