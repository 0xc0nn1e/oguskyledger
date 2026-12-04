from datetime import datetime

from db import connect, dict_cursor
from jst_dates import JST, jst_day_utc_bounds


def fmt_ts(ts):
    if not ts:
        return '-'
    dt = datetime.fromisoformat(ts)
    return dt.astimezone(JST).strftime('%Y-%m-%d %H:%M:%S JST')

today = datetime.now(JST).strftime('%Y-%m-%d')
bounds = jst_day_utc_bounds(today)

conn = connect()
cur = dict_cursor(conn)

cur.execute("SELECT COUNT(*) AS c FROM sightings_raw WHERE seen_at >= %s AND seen_at < %s", bounds)
rows_today = cur.fetchone()['c']

cur.execute("SELECT COUNT(DISTINCT icao) AS c FROM sightings_raw WHERE seen_at >= %s AND seen_at < %s", bounds)
unique_today = cur.fetchone()['c']

cur.execute(
    '''
    SELECT COALESCE(category, '-') AS category, COUNT(DISTINCT icao) AS c
    FROM sightings_raw
    WHERE seen_at >= %s AND seen_at < %s
    GROUP BY COALESCE(category, '-')
    ORDER BY c DESC
    LIMIT 10
    ''',
    bounds
)
by_category = cur.fetchall()

cur.execute(
    '''
    SELECT
      icao,
      COALESCE(MAX(flight), '') AS flight,
      COUNT(*) AS samples,
      MIN(seen_at) AS first_seen,
      MAX(seen_at) AS last_seen
    FROM sightings_raw
    WHERE seen_at >= %s AND seen_at < %s
    GROUP BY icao
    ORDER BY samples DESC, last_seen DESC
    LIMIT 10
    ''',
    bounds
)
top_seen = cur.fetchall()

conn.close()

print(f'Daily Summary: {today}')
print(f'Total rows: {rows_today}')
print(f'Unique aircraft: {unique_today}')
print('Top categories:')
for r in by_category:
    print(f"- {r['category']}: {r['c']}")
print('Top seen aircraft:')
for r in top_seen:
    flight = r['flight'].strip() if r['flight'] else '-'
    print(f"- {r['icao']} {flight} samples={r['samples']} first={fmt_ts(r['first_seen'])} last={fmt_ts(r['last_seen'])}")
