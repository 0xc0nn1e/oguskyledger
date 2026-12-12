"""一次性：清走接收機 glitch 留低嘅假紀錄。預設 dry-run，淨係列出會改乜。

三類：
1. sightings_raw 入面 gs > 800 kt 嘅 row → gs 設 NULL（raw_json 原值保留，同 ingest.py 而家嘅做法一致）
2. aircraft_passes 入面 max_gs > 800 kt 嘅 pass → raw 仲喺就由 raw 重算 min / max gs，
   raw 已經 prune 咗就設 NULL
3. 幽靈 pass：接收機 JSON 凍結咗嗰陣，成批機「連續見到」幾個鐘。認法：停留 ≥ 150 分鐘，
   而且（a）最少 3 個 pass 嘅開始時間同完結時間都相差 5 分鐘以內（真 pass 唔會成批同時開始
   同完結），或者（b）喺天上但高度同速度由頭到尾一個數都冇變過（凍結 JSON 重抄同一個快照；
   真機喺接收範圍飛兩個半鐘唔會咁）。
   淨係睇 4 日前嘅 pass：近期嘅仲喺 build_passes 重砌範圍，刪咗都會砌返

用法：
  .venv/bin/python scripts/fix_feed_glitches.py                           # dry-run
  .venv/bin/python scripts/fix_feed_glitches.py --apply                   # 改 1、2
  .venv/bin/python scripts/fix_feed_glitches.py --apply --delete-phantom  # 連 3 都刪

寫 DB 之前會將受影響嘅 row 原文寫入 data/fix-backup-<UTC 時間>.jsonl；成個修改一個 transaction，
同 build_passes 攞同一把鎖，唔會同每分鐘嘅重砌撞。
"""

import argparse
import json
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / 'src'))

from db import connect, dict_cursor  # noqa: E402
from feed_filters import MAX_GS_KT as MAX_GS  # noqa: E402  ingest 寫入時用同一個上限

LONG_PASS_MINUTES = 150
CLUSTER_MIN = 3
CLUSTER_WINDOW = timedelta(minutes=5)
SAFE_AGE = timedelta(days=4)  # build_passes 重砌 3 日 + buffer


def phantom_clusters(passes):
    """passes：長 pass（dict，要有 first_seen / last_seen ISO string），回幽靈 pass 群組（list of list）。

    按 last_seen 排，相鄰完結時間相差 ≤ 5 分鐘就算同一組；組入面開始時間嘅跨度都要 ≤ 5 分鐘，
    而且最少 CLUSTER_MIN 個先算。
    """
    ordered = sorted(passes, key=lambda p: datetime.fromisoformat(p['last_seen']))
    groups, current = [], []
    for p in ordered:
        end = datetime.fromisoformat(p['last_seen'])
        if current and end - datetime.fromisoformat(current[-1]['last_seen']) > CLUSTER_WINDOW:
            groups.append(current)
            current = []
        current.append(p)
    if current:
        groups.append(current)
    out = []
    for g in groups:
        starts = [datetime.fromisoformat(p['first_seen']) for p in g]
        if len(g) >= CLUSTER_MIN and max(starts) - min(starts) <= CLUSTER_WINDOW:
            out.append(g)
    return out


def frozen_copy(p):
    """喺天上但高度同速度由頭到尾一個數都冇變過：凍結 JSON 不停重抄同一個快照。"""
    return (p['min_alt_baro'] is not None and p['min_alt_baro'] == p['max_alt_baro']
            and p['min_gs'] is not None and p['min_gs'] > 0 and p['min_gs'] == p['max_gs'])


def _minutes(p):
    return (datetime.fromisoformat(p['last_seen'])
            - datetime.fromisoformat(p['first_seen'])).total_seconds() / 60


def collect(cur, now):
    cur.execute('SELECT id, icao, flight, seen_at, gs FROM sightings_raw WHERE gs > %s ORDER BY id',
                (MAX_GS,))
    raw = cur.fetchall()
    cur.execute('SELECT * FROM aircraft_passes WHERE max_gs > %s ORDER BY pass_id', (MAX_GS,))
    speed = cur.fetchall()
    # 長 pass 喺 Python 度篩：first / last_seen 係字串，SQL 計分鐘要 STR_TO_DATE，唔使搞
    cutoff = (now - SAFE_AGE).isoformat(timespec='microseconds')
    cur.execute('SELECT * FROM aircraft_passes WHERE last_seen < %s AND samples >= 3', (cutoff,))
    long_passes = [p for p in cur.fetchall() if _minutes(p) >= LONG_PASS_MINUTES]
    clusters = phantom_clusters(long_passes)
    clustered = {p['pass_id'] for g in clusters for p in g}
    lone = [p for p in long_passes if p['pass_id'] not in clustered and frozen_copy(p)]
    return raw, speed, clusters, lone


def recompute_speed(cur, p):
    """raw 仲喺就由 raw 重算（剔走 > MAX_GS），回 (min_gs, max_gs, 來源)。"""
    cur.execute('SELECT COUNT(*) AS n FROM sightings_raw WHERE icao = %s AND seen_at >= %s '
                'AND seen_at <= %s', (p['icao'], p['first_seen'], p['last_seen']))
    if cur.fetchone()['n']:
        cur.execute('SELECT MIN(gs) AS mn, MAX(gs) AS mx FROM sightings_raw WHERE icao = %s '
                    'AND seen_at >= %s AND seen_at <= %s AND gs IS NOT NULL AND gs <= %s',
                    (p['icao'], p['first_seen'], p['last_seen'], MAX_GS))
        r = cur.fetchone()
        return r['mn'], r['mx'], 'raw 重算'
    min_gs = None if p['min_gs'] is not None and p['min_gs'] > MAX_GS else p['min_gs']
    return min_gs, None, 'raw 已 prune，設 NULL'


def show(raw, speed, clusters, lone):
    print(f'1. raw gs > {MAX_GS} kt：{len(raw)} 行')
    for r in raw:
        print(f"   id={r['id']} {r['icao']} {(r['flight'] or '-').strip():8} {r['seen_at'][:19]}Z gs={r['gs']}")
    print(f'2. pass max_gs > {MAX_GS} kt：{len(speed)} 個')
    for p in speed:
        print(f"   pass_id={p['pass_id']} {p['icao']} {(p['flight'] or '-').strip():8} {p['pass_date']} "
              f"min_gs={p['min_gs']} max_gs={p['max_gs']} samples={p['samples']}")
    total = sum(len(g) for g in clusters) + len(lone)
    print(f'3. 幽靈 pass：{total} 個（--delete-phantom 先會刪）')
    print(f'   (a) 成批同時開始同完結：{len(clusters)} 組')
    for g in clusters:
        mins = [round(_minutes(p)) for p in g]
        flights = sorted({(p['flight'] or '-').strip() for p in g})
        print(f"   {g[0]['pass_date']} {len(g):2} 個  {g[0]['first_seen'][11:16]}–{g[-1]['last_seen'][11:16]}Z  "
              f"停留 {min(mins)}–{max(mins)} 分鐘  {', '.join(flights[:6])}{' …' if len(flights) > 6 else ''}")
    print(f'   (b) 唔夠 3 個一組，但高度同速度由頭到尾冇變過：{len(lone)} 個')
    for p in lone:
        print(f"   {p['pass_date']} {p['icao']} {(p['flight'] or '-').strip():8} "
              f"{p['first_seen'][11:16]}–{p['last_seen'][11:16]}Z  停留 {round(_minutes(p))} 分鐘  "
              f"{p['max_alt_baro']:.0f} ft {p['max_gs']} kt")


def main():
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument('--apply', action='store_true', help='真係改 DB（1、2）')
    ap.add_argument('--delete-phantom', action='store_true', help='連幽靈 pass 都刪（要同 --apply 一齊用）')
    args = ap.parse_args()
    if args.delete_phantom and not args.apply:
        ap.error('--delete-phantom 要同 --apply 一齊用')

    now = datetime.now(timezone.utc)
    conn = connect()
    cur = dict_cursor(conn)
    try:
        if args.apply:
            cur.execute("SELECT GET_LOCK('plane_history.build_passes', 30) AS locked")
            if cur.fetchone()['locked'] != 1:
                raise SystemExit('build_passes 用緊把鎖，遲啲再試')
        raw, speed, clusters, lone = collect(cur, now)
        show(raw, speed, clusters, lone)
        if not args.apply:
            print('dry-run：冇改任何嘢。睇清楚上面清單先加 --apply（同 --delete-phantom）。')
            return
        phantom = [p for g in clusters for p in g] + lone if args.delete_phantom else []

        backup = ROOT / 'data' / f'fix-backup-{now:%Y%m%dT%H%M%SZ}.jsonl'
        with backup.open('x', encoding='utf-8') as f:
            for table, rows in (('sightings_raw', raw), ('aircraft_passes', speed + phantom)):
                for row in rows:
                    f.write(json.dumps({'table': table, 'row': row}, ensure_ascii=False, default=str) + '\n')

        cur.executemany('UPDATE sightings_raw SET gs = NULL WHERE id = %s', [(r['id'],) for r in raw])
        for p in speed:
            min_gs, max_gs, how = recompute_speed(cur, p)
            cur.execute('UPDATE aircraft_passes SET min_gs = %s, max_gs = %s WHERE pass_id = %s',
                        (min_gs, max_gs, p['pass_id']))
            print(f"   pass_id={p['pass_id']}：{how} → min_gs={min_gs} max_gs={max_gs}")
        cur.executemany('DELETE FROM aircraft_passes WHERE pass_id = %s',
                        [(p['pass_id'],) for p in phantom])
        conn.commit()
        print(json.dumps({'raw_gs_nulled': len(raw), 'passes_speed_fixed': len(speed),
                          'phantom_deleted': len(phantom), 'backup': backup.name}, ensure_ascii=False))
    except BaseException:
        conn.rollback()
        raise
    finally:
        conn.close()


if __name__ == '__main__':
    main()
