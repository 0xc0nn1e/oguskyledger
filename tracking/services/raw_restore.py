"""將 `data/raw-archive/` 嘅日檔讀返入 `sightings_raw`（`manage.py restore_raw_archive` 同還原演習用）。

幾時用：DB 冇咗、由備份還原之後，MySQL 入面冇晒或者唔齊近 30 日嘅 raw（主 dump 唔包
`sightings_raw`，raw tail 淨係有未存檔嗰幾日）。單機頁嘅航跡同高度圖、forecast job 嘅高空風同
估目的地、分析 script 都要靠呢啲 row。

規則：
- 淨係補 MySQL 入面**一行都冇**嘅日子。有 row 嘅日子（就算唔齊）唔掂，費事同現有嘅 row 重複。
- 預設淨係睇保留期（30 日）入面嘅日子：再舊嘅寫咗入去，pipeline 嘅 `prune_raw.py` 下一轉就刪返。
- 預設用返存檔入面原本嘅 id；撞咗現有 row 嘅 id，嗰日成日唔寫（caller rollback），可以改用
  `new_ids` 由 MySQL 派新 id（冇其他表用 `sightings_raw.id`）。
- `raw_json` 喺存檔入面係 parse 咗嘅 object，寫返入去係 compact JSON：內容一樣，空格可能同原本唔同。
"""

import gzip
import json
import zlib
from datetime import timedelta, timezone

from src import raw_archive

# MySQL 留幾多日 raw：同 src/prune_raw.py 嘅 RETENTION_DAYS 一樣（嗰個係 script，import 會執行）
RETENTION_DAYS = 30
CHUNK = 1000   # 每次 executemany 幾多行


class RestoreError(RuntimeError):
    """存檔讀唔到，或者寫完對唔上數。"""


def read_day(day, archive_dir=None):
    """逐行讀一日嘅存檔，出 tuple（次序同 `raw_archive.COLUMNS`）。

    順手驗：gzip 完整、每行係 JSON、`seen_at` 真係屬於嗰個 UTC 日。唔啱就 raise RestoreError。
    """
    path = raw_archive.archive_path(day, archive_dir)
    count = 0
    try:
        with gzip.open(path, 'rt', encoding='utf-8') as f:
            for line in f:
                count += 1
                rec = json.loads(line)
                if raw_archive.utc_day(rec['seen_at']) != day:
                    raise ValueError(f'seen_at {rec["seen_at"]} 唔屬於呢日')
                raw = rec.get('raw_json')
                if not isinstance(raw, str):
                    raw = json.dumps(raw, ensure_ascii=False, separators=(',', ':'))
                yield tuple(raw if col == 'raw_json' else rec.get(col) for col in raw_archive.COLUMNS)
    except (OSError, EOFError, zlib.error, ValueError, KeyError, TypeError) as e:
        raise RestoreError(f'{path.name} 第 {count} 行附近讀唔到：{e}') from e


def count_rows(cursor, day):
    """MySQL 入面嗰個 UTC 日有幾多行 raw。"""
    lo, hi = raw_archive.day_bounds(day)
    cursor.execute('SELECT COUNT(*) FROM sightings_raw WHERE seen_at >= %s AND seen_at < %s', (lo, hi))
    return cursor.fetchone()[0]


def oldest_kept_day(now):
    """保留期入面最舊嗰個 UTC 日：再舊嘅日子成日都會俾 prune 刪走。"""
    return (now - timedelta(days=RETENTION_DAYS)).astimezone(timezone.utc).date()


def day_range(first, last):
    days = []
    while first <= last:
        days.append(first)
        first += timedelta(days=1)
    return days


def default_range(now, archive_dir=None):
    """冇指定日子就睇保留期入面嘅日子，到最新嗰個存檔為止；冇存檔回空 list。"""
    archived = raw_archive.archived_days(archive_dir)
    if not archived:
        return []
    return day_range(oldest_kept_day(now), max(archived))


def plan(cursor, days, now, include_expired=False, archive_dir=None):
    """每日一個 dict：`day`、`action`，有檔就多 `file_bytes` 同 `db_rows`。

    action：`restore`（會寫）、`has_rows`（MySQL 已經有 row，唔掂）、`expired`（過咗保留期，
    冇加 include_expired 就唔寫）、`no_file`（冇呢日嘅存檔）。
    """
    archived = raw_archive.archived_days(archive_dir)
    oldest = oldest_kept_day(now)
    out = []
    for day in days:
        item = {'day': day.isoformat()}
        if day not in archived:
            item['action'] = 'no_file'
        else:
            item['file_bytes'] = raw_archive.archive_path(day, archive_dir).stat().st_size
            item['db_rows'] = count_rows(cursor, day)
            if item['db_rows']:
                item['action'] = 'has_rows'
            elif day < oldest and not include_expired:
                item['action'] = 'expired'
            else:
                item['action'] = 'restore'
        out.append(item)
    return out


def restore_day(cursor, day, new_ids=False, archive_dir=None):
    """將一日嘅存檔寫入 `sightings_raw`，回寫入行數。

    唔 commit 亦唔 rollback：caller 包一個 transaction，呢度 raise（RestoreError，或者 DB 嘅
    IntegrityError = id 撞咗）就要 rollback，嗰日一行都唔留。
    """
    columns = raw_archive.COLUMNS[1:] if new_ids else raw_archive.COLUMNS
    sql = (f'INSERT INTO sightings_raw ({", ".join(columns)}) '
           f'VALUES ({", ".join(["%s"] * len(columns))})')
    total, batch = 0, []
    for row in read_day(day, archive_dir):
        batch.append(row[1:] if new_ids else row)
        if len(batch) >= CHUNK:
            cursor.executemany(sql, batch)
            total += len(batch)
            batch = []
    if batch:
        cursor.executemany(sql, batch)
        total += len(batch)
    found = count_rows(cursor, day)
    if found != total:
        raise RestoreError(f'{day} 寫入 {total} 行，但 MySQL 數到 {found} 行')
    return total
