"""國家名統一做中文：執返 aircraft_registry_cache 同 aircraft_passes 入面嘅舊值。

`manage.py normalise_countries`（預設淨係預覽，加 `--apply` 先寫）。規則同日常寫入用同一個
`src/country_names.resolve()`：
  - 英文名 → 中文名（以前接收機頁面嘅 "Germany" 呢類照抄咗入 DB）
  - 登記號講明嘅地區：B-HXX → 香港、B-MXX → 澳門、VP-CXX → 開曼群島 …
  - 「未知」／空值而又有登記號 → ICAO 位址區段嘅國家（冇登記嘅唔估，原因睇 resolve()）
估唔到就唔郁：唔會將空值寫做「未知」，亦唔會整走現有值。

改之前逐行將原值寫入 data/country-fix-<UTC 時間>.jsonl.gz（registry 照 icao、pass 照 pass_id），
要還原就照返寫。registry 每批一個 transaction，淨係改仲係原值嗰啲行；pass 分批做，每批攞
build_passes 同一把鎖，唔會同每分鐘嘅重砌撞。可以重複行：執完再行應該 0 改動。
"""

import gzip
import json
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path

from django.conf import settings
from django.db import connection, transaction

from src import country_names
from tracking.services.route_import import BACKFILL_CHUNK, PASS_LOCK, RouteImportError

REGISTRY_CHUNK = 500


def planned(icao, registration, old):
    """呢行嘅 country 應該改做乜；唔使改（或者估唔到）就回 None。"""
    new = country_names.resolve(icao, registration, existing=old)
    if new == old or new == country_names.UNKNOWN:
        return None
    return new


def _pairs(counter):
    """{(舊, 新): 行數} → [[舊, 新, 行數], …]，多嘅行先。"""
    return [[old, new, n] for (old, new), n in
            sorted(counter.items(), key=lambda kv: (-kv[1], kv[0][0] or '', kv[0][1]))]


def _fix_registry(out, apply):
    """回 ({icao: 登記號}, 結果 dict)。"""
    with connection.cursor() as cur:
        cur.execute('SELECT icao, registration, country FROM aircraft_registry_cache ORDER BY icao')
        rows = cur.fetchall()
    changes = [(new, icao, old) for icao, registration, old in rows
               if (new := planned(icao, registration, old))]
    updated = 0
    if apply:
        for i in range(0, len(changes), REGISTRY_CHUNK):
            chunk = changes[i:i + REGISTRY_CHUNK]
            for _new, icao, old in chunk:
                out.write(json.dumps({'table': 'registry', 'icao': icao, 'country': old},
                                     ensure_ascii=False) + '\n')
            out.flush()   # 原值落咗碟先改 DB
            with transaction.atomic(), connection.cursor() as cur:
                # `<=>`：其他 job 啱啱改咗呢行就唔好冚走佢
                cur.executemany('UPDATE aircraft_registry_cache SET country = %s '
                                'WHERE icao = %s AND country <=> %s', chunk)
                updated += max(cur.rowcount, 0)
    result = {'scanned': len(rows), 'to_change': len(changes),
              'updated': updated if apply else None,
              'pairs': _pairs(Counter((old, new) for new, _icao, old in changes))}
    return {icao: registration for icao, registration, _old in rows}, result


def _fix_passes(registrations, out, apply):
    scanned = changed = 0
    pairs = Counter()
    last_id = 0
    while True:
        with connection.cursor() as cur:
            if apply:
                cur.execute('SELECT GET_LOCK(%s, 30)', [PASS_LOCK])
                if cur.fetchone()[0] != 1:
                    raise RouteImportError('build_passes 鎖住咗超過 30 秒，遲啲再試')
            try:
                with transaction.atomic():
                    cur.execute('SELECT pass_id, icao, country FROM aircraft_passes '
                                'WHERE pass_id > %s ORDER BY pass_id LIMIT %s',
                                [last_id, BACKFILL_CHUNK])
                    rows = cur.fetchall()
                    updates = []
                    for pass_id, icao, old in rows:
                        new = planned(icao, registrations.get(icao), old)
                        if not new:
                            continue
                        pairs[(old, new)] += 1
                        updates.append((new, pass_id))
                        if out:
                            out.write(json.dumps({'table': 'pass', 'pass_id': pass_id, 'country': old},
                                                 ensure_ascii=False) + '\n')
                    changed += len(updates)
                    if updates and apply:
                        out.flush()   # 原值落咗碟先改 DB
                        cur.executemany('UPDATE aircraft_passes SET country = %s WHERE pass_id = %s',
                                        updates)
            finally:
                if apply:
                    cur.execute('SELECT RELEASE_LOCK(%s)', [PASS_LOCK])
        if not rows:
            break
        scanned += len(rows)
        last_id = rows[-1][0]
    return {'scanned': scanned, 'to_change': changed, 'updated': changed if apply else None,
            'pairs': _pairs(pairs)}


def normalise(apply=False):
    """執 registry 同 pass 嘅國家名。apply=False 淨係計會改乜，乜都唔寫。回結果 dict。"""
    stamp = datetime.now(timezone.utc).strftime('%Y%m%d-%H%M%S')
    backup = Path(settings.BASE_DIR) / 'data' / f'country-fix-{stamp}.jsonl.gz'
    out = gzip.open(backup, 'wt', encoding='utf-8') if apply else None
    try:
        registrations, registry = _fix_registry(out, apply)
        passes = _fix_passes(registrations, out, apply)
    finally:
        if out:
            out.close()
    return {'registry': registry, 'passes': passes,
            'backup': str(backup.relative_to(settings.BASE_DIR)) if apply else None,
            'applied': apply}
