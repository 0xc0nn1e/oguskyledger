"""航空公司名：重建 callsign_operators、補舊 pass 嘅 operator。

`manage.py import_vrs_routes` 同 `daily_maintenance`（每日 04:30）共用，緊接住航線匯入行，
用同一個 VRS standing-data clone。揀名規則睇 `src/vrs_lookup.py`。

補舊 pass（`backfill_pass_operators`）：淨係掂 operator 係空嘅 pass（FR24 寫落嘅 `-` 都唔掂）。
改之前逐行將原值寫入 data/operator-backfill-<UTC 時間>.jsonl.gz，要還原就照 pass_id 寫返。
分批做，每批攞 build_passes 同一把鎖，唔會同每分鐘嘅重砌撞。
"""

import gzip
import json
from collections import defaultdict
from datetime import datetime, timezone
from pathlib import Path

from django.conf import settings
from django.db import connection, transaction

from src import vrs_lookup, vrs_routes
from tracking.models import CallsignOperator
from tracking.services.route_import import (
    BACKFILL_CHUNK,
    MIN_KEEP_RATIO,
    PASS_LOCK,
    RouteImportError,
    clone_dir,
)


def operator_history():
    """`{代號: {operator 名: pass 數}}`，由 aircraft_passes 數（FR24 寫落嘅 `-` 唔計）。"""
    history = defaultdict(dict)
    with connection.cursor() as cur:
        cur.execute(
            """SELECT UPPER(LEFT(flight, 3)), operator, COUNT(*) FROM aircraft_passes
               WHERE flight REGEXP '^[A-Za-z]{3}[0-9]'
                 AND operator IS NOT NULL AND operator NOT IN ('', '-')
               GROUP BY UPPER(LEFT(flight, 3)), operator""")
        for code, operator, n in cur.fetchall():
            history[code][operator] = history[code].get(operator, 0) + n
    return history


def import_operators(dry_run=False):
    """重建 callsign_operators；回 (結果 dict, {代號: (名, 來源)})。dry_run 淨係計，唔寫表。"""
    airlines = vrs_lookup.load_airlines(clone_dir())
    if not airlines:
        raise RouteImportError('讀唔到 VRS airlines（clone 未有 airlines/schema-01？）')
    table = vrs_lookup.build_operator_table(operator_history(), airlines)
    old = {d: (n, s) for d, n, s in
           CallsignOperator.objects.values_list('designator', 'name', 'source')}
    if len(old) > 1000 and len(table) < len(old) * MIN_KEEP_RATIO:
        raise RouteImportError(f'新表得 {len(table)} 個代號，舊表有 {len(old)} 個，唔覆寫（VRS 資料可能有問題）')
    if not dry_run:
        with transaction.atomic():
            CallsignOperator.objects.all().delete()
            CallsignOperator.objects.bulk_create(
                [CallsignOperator(designator=d, name=n, source=s) for d, (n, s) in sorted(table.items())],
                batch_size=2000)
    result = {'stored': len(table),
              'history': sum(1 for _, s in table.values() if s == 'history'),
              'vrs': sum(1 for _, s in table.values() if s == 'vrs'),
              'added': len(table.keys() - old.keys()),
              'removed': len(old.keys() - table.keys()),
              'changed': sum(1 for k in table.keys() & old.keys() if table[k] != old[k]),
              'dry_run': dry_run}
    return result, table


def backfill_pass_operators(table, route_callsigns, dry_run=False):
    """冇 operator 嘅舊 pass 用 callsign 補名。回結果 dict。

    `table` = import_operators() 回嗰個；`route_callsigns` = callsign_routes 有嘅 callsign（旁證用）。
    """
    stamp = datetime.now(timezone.utc).strftime('%Y%m%d-%H%M%S')
    backup = Path(settings.BASE_DIR) / 'data' / f'operator-backfill-{stamp}.jsonl.gz'
    root = clone_dir()
    aircraft_cache = {}
    scanned = filled = 0
    by_source = defaultdict(int)
    last_id = 0
    out = None if dry_run else gzip.open(backup, 'wt', encoding='utf-8')
    try:
        while True:
            with connection.cursor() as cur:
                if not dry_run:
                    cur.execute('SELECT GET_LOCK(%s, 30)', [PASS_LOCK])
                    if cur.fetchone()[0] != 1:
                        raise RouteImportError('build_passes 鎖住咗超過 30 秒，遲啲再試')
                try:
                    with transaction.atomic():
                        cur.execute('SELECT pass_id, icao, flight, operator FROM aircraft_passes '
                                    'WHERE pass_id > %s ORDER BY pass_id LIMIT %s',
                                    [last_id, BACKFILL_CHUNK])
                        rows = cur.fetchall()
                        updates = []
                        for pass_id, icao, flight, old in rows:
                            if (old or '').strip():
                                continue
                            if icao not in aircraft_cache:
                                aircraft_cache[icao] = vrs_lookup.aircraft_row(root, icao)
                            has_route = vrs_routes.normalise_callsign(flight) in route_callsigns
                            name, source = vrs_lookup.operator_name(table, flight, has_route,
                                                                    aircraft_cache[icao])
                            if not name:
                                continue
                            filled += 1
                            by_source[source] += 1
                            updates.append((name, pass_id))
                            if out:
                                out.write(json.dumps({'pass_id': pass_id, 'operator': old},
                                                     ensure_ascii=False) + '\n')
                        if updates and not dry_run:
                            out.flush()   # 原值落咗碟先改 DB
                            cur.executemany('UPDATE aircraft_passes SET operator = %s '
                                            'WHERE pass_id = %s', updates)
                finally:
                    if not dry_run:
                        cur.execute('SELECT RELEASE_LOCK(%s)', [PASS_LOCK])
            if not rows:
                break
            scanned += len(rows)
            last_id = rows[-1][0]
    finally:
        if out:
            out.close()
    return {'scanned': scanned, 'filled': filled, 'by_source': dict(by_source),
            'backup': None if dry_run else str(backup.relative_to(settings.BASE_DIR)),
            'dry_run': dry_run}
