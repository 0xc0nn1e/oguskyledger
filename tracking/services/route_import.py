"""VRS 航線匯入：更新 standing-data clone、重建 callsign_routes、補舊 pass 航線。

`manage.py import_vrs_routes` 同 `daily_maintenance`（每日 04:30）共用。對外只做 git bulk 下載，
唔會送 callsign 或者座標出去。接收機座標由 config.json 讀，淨係喺記憶體用嚟揀合理航線。

補舊 pass（`backfill_passes`）：VRS 有合理航線嘅 pass 改用 VRS，冇就保留原值（FR24 舊航線）。
改之前逐行將原值寫入 data/route-backfill-<UTC 時間>.jsonl.gz，要還原就照 pass_id 寫返。
分批做，每批攞 build_passes 同一把鎖，唔會同每分鐘嘅重砌撞。
VRS 只有「而家」嘅航線表；2026-12 量過，同當時嘅 VRS 版本比，舊 pass 約 1% 航線唔同（多數係換咗目的地）。
"""

import gzip
import json
import os
import subprocess
from datetime import datetime, timezone
from pathlib import Path

from django.conf import settings
from django.db import connection, transaction

from src import vrs_routes
from tracking.models import CallsignRoute

REPO_URL = 'https://github.com/vradarserver/standing-data.git'
# aircraft / airlines 係 2026-12 加：補登記同航空公司名（src/vrs_lookup.py）
SPARSE_PATHS = ('routes/schema-01', 'airports/schema-01', 'aircraft/schema-01', 'airlines/schema-01')
GIT_TIMEOUT = 600
# 新資料少過舊表一半就當 VRS 嗰邊出事，唔覆寫：一個壞 commit 唔可以洗走成張表
MIN_KEEP_RATIO = 0.5
BACKFILL_CHUNK = 5000
PASS_LOCK = 'plane_history.build_passes'


class RouteImportError(RuntimeError):
    pass


def clone_dir():
    return Path(settings.BASE_DIR) / 'data' / 'vrs-standing-data'


def _git(*args, cwd=None):
    env = {**os.environ, 'GIT_TERMINAL_PROMPT': '0'}
    try:
        res = subprocess.run(['git', *args], cwd=cwd, env=env, capture_output=True, text=True,
                             timeout=GIT_TIMEOUT)
    except (OSError, subprocess.TimeoutExpired) as e:
        raise RouteImportError(f'git {args[0]}：{e}') from e
    if res.returncode != 0:
        raise RouteImportError(f'git {args[0]} 失敗：{res.stderr.strip()[:200]}')
    return res.stdout.strip()


def fetch(target):
    """冇 clone 就 sparse clone（只攞 SPARSE_PATHS），有就換到最新一個 commit。"""
    if not (target / '.git').is_dir():
        target.parent.mkdir(parents=True, exist_ok=True)
        _git('clone', '--quiet', '--depth', '1', '--filter=blob:none', '--sparse',
             REPO_URL, str(target))
    else:
        _git('fetch', '--quiet', '--depth', '1', 'origin', 'main', cwd=target)
        _git('reset', '--quiet', '--hard', 'FETCH_HEAD', cwd=target)
    # 每次都 set 一次：舊 clone 得 routes 同 airports，SPARSE_PATHS 加咗嘢要補返
    _git('sparse-checkout', 'set', *SPARSE_PATHS, cwd=target)


def head(target):
    commit, _, when = _git('log', '-1', '--format=%h %cI', cwd=target).partition(' ')
    return commit, when


def receiver():
    rx = settings.PLANE_HISTORY.get('receiver') or {}
    try:
        return float(rx['lat']), float(rx['lon'])
    except (KeyError, TypeError, ValueError) as e:
        raise RouteImportError('config.json 冇 receiver.lat / receiver.lon') from e


def fr24_labels():
    """FR24 舊資料（snapshot 同 registry）入面每個「城市 (IATA)」出現幾多次。

    唔讀 aircraft_passes：補完航線之後 passes 有 VRS 寫法，會倒灌返嚟。
    """
    with connection.cursor() as cur:
        cur.execute(
            """SELECT label, COUNT(*) FROM (
                 SELECT TRIM(from_airport) AS label FROM aircraft_route_snapshots
                 UNION ALL SELECT TRIM(to_airport) FROM aircraft_route_snapshots
                 UNION ALL SELECT TRIM(from_airport) FROM aircraft_registry_cache
                 UNION ALL SELECT TRIM(to_airport) FROM aircraft_registry_cache
               ) t WHERE COALESCE(label, '') <> '' GROUP BY label""")
        return dict(cur.fetchall())


def import_routes(do_fetch=True, dry_run=False):
    """重建 callsign_routes；回 (結果 dict, {callsign: (from, to)})。dry_run 淨係計，唔寫表。"""
    target = clone_dir()
    if do_fetch:
        fetch(target)
    elif not (target / '.git').is_dir():
        raise RouteImportError(f'{target.name} 未有 clone，第一次唔可以 --no-fetch')
    commit, commit_at = head(target)
    airports = vrs_routes.load_airports(target)
    routes = vrs_routes.load_routes(target)
    if not airports or not routes:
        raise RouteImportError(f'讀唔到 VRS 資料（airports {len(airports)}、routes {len(routes)}）')
    rows = vrs_routes.build_routes(routes, airports, receiver(),
                                   vrs_routes.city_names(fr24_labels()))
    new = {r['callsign']: (r['from_airport'], r['to_airport']) for r in rows}
    old = {cs: (f, t) for cs, f, t in
           CallsignRoute.objects.values_list('callsign', 'from_airport', 'to_airport')}
    if len(old) > 1000 and len(new) < len(old) * MIN_KEEP_RATIO:
        raise RouteImportError(f'新航線得 {len(new)} 條，舊表有 {len(old)} 條，唔覆寫（VRS 資料可能有問題）')
    if not dry_run:
        with transaction.atomic():
            CallsignRoute.objects.all().delete()
            CallsignRoute.objects.bulk_create([CallsignRoute(**r) for r in rows], batch_size=2000)
    result = {'commit': commit, 'commit_at': commit_at, 'vrs_callsigns': len(routes),
              'stored': len(new), 'added': len(new.keys() - old.keys()),
              'removed': len(old.keys() - new.keys()),
              'changed': sum(1 for k in new.keys() & old.keys() if new[k] != old[k]),
              'dry_run': dry_run}
    return result, new


def backfill_passes(route_map, dry_run=False):
    """VRS 有合理航線嘅 pass 改用 VRS，冇就保留原值。回結果 dict。

    filled = 原本冇航線，replaced = 原本有（FR24）但唔同。
    """
    stamp = datetime.now(timezone.utc).strftime('%Y%m%d-%H%M%S')
    backup = Path(settings.BASE_DIR) / 'data' / f'route-backfill-{stamp}.jsonl.gz'
    scanned = filled = replaced = 0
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
                        cur.execute('SELECT pass_id, flight, from_airport, to_airport '
                                    'FROM aircraft_passes WHERE pass_id > %s '
                                    'ORDER BY pass_id LIMIT %s', [last_id, BACKFILL_CHUNK])
                        rows = cur.fetchall()
                        updates = []
                        for pass_id, flight, old_from, old_to in rows:
                            new = route_map.get(vrs_routes.normalise_callsign(flight))
                            if not new or (old_from, old_to) == new:
                                continue
                            if (old_from or '').strip() or (old_to or '').strip():
                                replaced += 1
                            else:
                                filled += 1
                            updates.append((new[0], new[1], pass_id))
                            if out:
                                out.write(json.dumps({'pass_id': pass_id, 'from_airport': old_from,
                                                      'to_airport': old_to}, ensure_ascii=False) + '\n')
                        if updates and not dry_run:
                            out.flush()   # 原值落咗碟先改 DB
                            cur.executemany('UPDATE aircraft_passes SET from_airport = %s, '
                                            'to_airport = %s WHERE pass_id = %s', updates)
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
    return {'scanned': scanned, 'filled': filled, 'replaced': replaced,
            'backup': None if dry_run else str(backup.relative_to(settings.BASE_DIR)),
            'dry_run': dry_run}
