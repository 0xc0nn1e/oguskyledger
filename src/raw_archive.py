"""sightings_raw 每日存檔：gzip JSONL，一個 UTC 日一個檔。

點解要有：`src/prune_raw.py` 喺 MySQL 只留 30 日 raw，但風速、氣溫、位置、rssi 呢類
分析要用嘅欄位全部喺 raw 度（`aircraft_passes` 得聚合值）。存檔令 raw 可以長期留，
MySQL 照舊只留 30 日。

規則：
- 檔名 `data/raw-archive/sightings-YYYY-MM-DD.jsonl.gz`，按 UTC 日分。`seen_at` 全部係
  `+00:00` ISO string，所以 UTC 日界可以直接用字串範圍查，食到 `idx_sightings_seen_at`。
- 每行一條 row：表嘅 14 欄，`raw_json` parse 成 object（parse 唔到就保留原字串）。
- 檔一存在就代表嗰日已經完整存檔：先寫同目錄暫存檔，讀返數行數對得上先 `os.replace()`。
- `prune_raw.py` 用 `prune_cutoff()`：未存檔嘅日子一律唔刪。存檔壞咗只會令 raw 喺 MySQL
  慢慢積，唔會失資料。
"""

import gzip
import json
import os
import re
import tempfile
from datetime import date, datetime, time, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
ARCHIVE_DIR = ROOT / 'data' / 'raw-archive'
UTC = timezone.utc

# 一日完咗之後等幾耐先匯出：23:59 尾開始嘅嗰輪 ingest 要寫完先封檔。
GRACE = timedelta(minutes=10)
# 每輪最多匯出幾多日：第一次開或者停機後分幾個 pipeline cycle 追，唔會一輪做太耐。
MAX_DAYS_PER_RUN = 3

COLUMNS = ('id', 'seen_at', 'receiver_name', 'source_name', 'icao', 'flight', 'category',
           'alt_baro', 'alt_geom', 'gs', 'track', 'lat', 'lon', 'raw_json')

_FILE_RE = re.compile(r'^sightings-(\d{4}-\d{2}-\d{2})\.jsonl\.gz$')


def archive_path(day, archive_dir=None):
    return Path(archive_dir or ARCHIVE_DIR) / f'sightings-{day.isoformat()}.jsonl.gz'


def archived_days(archive_dir=None):
    """已存檔嘅 UTC 日（set of date）。暫存檔（`.sightings-*.tmp`）唔計。"""
    d = Path(archive_dir or ARCHIVE_DIR)
    if not d.is_dir():
        return set()
    return {date.fromisoformat(m.group(1))
            for m in (_FILE_RE.match(p.name) for p in d.iterdir()) if m}


def day_start(day):
    """UTC 日嘅 00:00（aware datetime）。"""
    return datetime.combine(day, time.min, tzinfo=UTC)


def utc_day(seen_at):
    """`seen_at` ISO string → UTC 日。"""
    return datetime.fromisoformat(seen_at).astimezone(UTC).date()


def iso_bound(dt):
    """MySQL 字串比較用嘅界線，一定帶 6 位微秒。

    `seen_at` 係 utf8mb4_unicode_ci，呢個 collation 將 `.` 排喺 `+` 前面（同 ASCII 相反）。
    冇微秒嘅界線 `…T00:00:00+00:00` 會令 `…T00:00:00.348311+00:00` 判做細過佢，
    即係每日第一秒嘅 row 會跌落前一日（實測 2026-11-12 有 4 行）。帶微秒之後
    兩邊每個位都係同類字元，比較結果同時間先後一致。
    """
    return dt.astimezone(UTC).isoformat(timespec='microseconds')


def day_bounds(day):
    """UTC 日嘅 `[lo, hi)` 字串界線，可以直接用喺 `seen_at >= lo AND seen_at < hi`。"""
    start = day_start(day)
    return iso_bound(start), iso_bound(start + timedelta(days=1))


def days_to_export(oldest_seen_at, archived, now):
    """要由 MySQL 匯出嘅日子（舊到新）。

    由 MySQL 最舊 raw 嗰日到已完結（過埋 GRACE）嘅最後一日，冇檔嘅就要匯出。
    最舊嗰日通常係半截（prune 剪咗前半），但 MySQL 已經冇更多，照樣匯出：
    唔匯出嘅話 `prune_cutoff()` 會永遠卡喺嗰日。
    """
    if not oldest_seen_at:
        return []
    last = (now - GRACE).astimezone(UTC).date() - timedelta(days=1)
    day = utc_day(oldest_seen_at)
    out = []
    while day <= last:
        if day not in archived:
            out.append(day)
        day += timedelta(days=1)
    return out


def prune_cutoff(retention_cutoff, oldest_seen_at, archived, now):
    """prune 用嘅 cutoff：保留期同「最舊未存檔日 00:00」取較早者。

    回 `(cutoff, floor)`，floor 係最舊未存檔日嘅 00:00 UTC（冇 raw 就 None）。
    今日一定未存檔，所以 floor 最遲係今日 00:00。
    """
    if not oldest_seen_at:
        return retention_cutoff, None
    day = utc_day(oldest_seen_at)
    today = now.astimezone(UTC).date()
    while day < today and day in archived:
        day += timedelta(days=1)
    floor = day_start(day)
    return min(retention_cutoff, floor), floor


def _row_json(row):
    rec = dict(zip(COLUMNS, row))
    try:
        rec['raw_json'] = json.loads(rec['raw_json'])
    except (TypeError, ValueError):
        pass  # 壞 JSON 照原字串留低，唔好為一行搞冧成日
    return json.dumps(rec, ensure_ascii=False, separators=(',', ':'))


def write_day_file(day, rows, expected=None, archive_dir=None):
    """將 rows（tuple，次序同 COLUMNS）寫成 day 嘅存檔，回寫入行數。

    先寫同目錄暫存檔，再讀返數行數（順帶驗 gzip CRC）；有 expected 就要對得上，
    唔啱就刪暫存檔再 raise。成功先 `os.replace()`，所以檔一存在就係完整。
    已有檔唔覆寫（FileExistsError）。
    """
    final = archive_path(day, archive_dir)
    if final.exists():
        raise FileExistsError(str(final))
    final.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = None
    try:
        with tempfile.NamedTemporaryFile(dir=final.parent, prefix='.sightings-',
                                         suffix='.tmp', delete=False) as tmp:
            tmp_path = Path(tmp.name)
            written = 0
            # mtime=0：gzip header 唔記時間，同一日重做會得到同一個檔
            with gzip.GzipFile(fileobj=tmp, mode='wb', compresslevel=6, mtime=0) as gz:
                for row in rows:
                    gz.write(_row_json(row).encode('utf-8') + b'\n')
                    written += 1
            tmp.flush()
            os.fsync(tmp.fileno())
        with gzip.open(tmp_path, 'rb') as f:
            readback = sum(1 for _ in f)
        if readback != written or (expected is not None and written != expected):
            raise RuntimeError(f'{day} 存檔行數唔啱：寫 {written}、讀返 {readback}、應有 {expected}')
        os.replace(tmp_path, final)
        tmp_path = None
        return written
    finally:
        if tmp_path is not None:
            tmp_path.unlink(missing_ok=True)


def oldest_seen_at(conn):
    """MySQL 入面最舊 raw 嘅 seen_at（冇 raw 回 None）。"""
    cur = conn.cursor()
    cur.execute('SELECT MIN(seen_at) FROM sightings_raw')
    row = cur.fetchone()
    cur.close()
    return row[0] if row else None


def export_day(conn, day, archive_dir=None):
    """由 MySQL 匯出一個 UTC 日，回行數。COUNT 同 SELECT 喺同一個 consistent snapshot。"""
    import pymysql.cursors  # 擺入嚟：pure function 同 test 唔使有 DB driver 都 import 到

    lo, hi = day_bounds(day)
    conn.rollback()  # 收咗之前 query 開嘅 transaction，SET TRANSACTION 先改得
    cur = conn.cursor()
    cur.execute('SET TRANSACTION ISOLATION LEVEL REPEATABLE READ')
    cur.execute('START TRANSACTION WITH CONSISTENT SNAPSHOT, READ ONLY')
    try:
        cur.execute('SELECT COUNT(*) FROM sightings_raw WHERE seen_at >= %s AND seen_at < %s',
                    (lo, hi))
        expected = cur.fetchone()[0]
        stream = conn.cursor(pymysql.cursors.SSCursor)
        try:
            stream.execute('SELECT ' + ', '.join(COLUMNS) + ' FROM sightings_raw '
                           'WHERE seen_at >= %s AND seen_at < %s ORDER BY seen_at, id', (lo, hi))
            return write_day_file(day, stream, expected=expected, archive_dir=archive_dir)
        finally:
            stream.close()
    finally:
        cur.close()
        conn.rollback()


def archive_status(oldest, now, archive_dir=None):
    """healthcheck 用：檔數、總大細、頭尾日子、仲有幾多日未存檔。"""
    days = archived_days(archive_dir)
    return {
        'files': len(days),
        'bytes': sum(archive_path(d, archive_dir).stat().st_size for d in days),
        'first': min(days).isoformat() if days else None,
        'latest': max(days).isoformat() if days else None,
        'pending': len(days_to_export(oldest, days, now)),
    }


# ---- 舊 SQL 備份（PyMySQL escape 嘅單行 INSERT）→ row；淨係 scripts/import_raw_dump_to_archive.py 用 ----

_INSERT_RE = re.compile(r'^INSERT INTO `?sightings_raw`? \(([^)]*)\) VALUES \((.*)\);\s*$', re.S)
_SQL_TOKEN = re.compile(
    r"""\s*(?:'((?:[^'\\]+|\\.|'')*)'|(NULL)|([-+]?[0-9][0-9.eE+-]*))\s*(?:,|$)""", re.S)
_SQL_UNESCAPE = re.compile(r"\\(.)|''", re.S)
_SQL_ESCAPES = {'0': '\0', 'b': '\b', 'n': '\n', 'r': '\r', 't': '\t', 'Z': '\x1a'}
_INT_RE = re.compile(r'[-+]?\d+')


def _sql_unescape(m):
    ch = m.group(1)
    if ch is None:
        return "'"  # '' 係單引號
    return _SQL_ESCAPES.get(ch, ch)


def parse_sql_values(text):
    """將 `VALUES (...)` 括號入面嘅 MySQL literal 拆成 Python 值。

    認 PyMySQL escape 出嚟嘅格式：'字串'（反斜線 escape）、NULL、整數、`38000.0e0` 呢類 float。
    其他寫法（例如多行 VALUES）會 raise ValueError，唔會靜靜雞拆錯。
    """
    out = []
    pos = 0
    while pos < len(text):
        m = _SQL_TOKEN.match(text, pos)
        if not m or m.end() == pos:
            raise ValueError(f'睇唔明 SQL 值：{text[pos:pos + 40]!r}')
        s, null, num = m.groups()
        if s is not None:
            out.append(_SQL_UNESCAPE.sub(_sql_unescape, s))
        elif null:
            out.append(None)
        elif _INT_RE.fullmatch(num):
            out.append(int(num))
        else:
            out.append(float(num))
        pos = m.end()
    return out


def parse_dump_line(line):
    """備份嘅一行 `INSERT INTO sightings_raw (...) VALUES (...);` → (columns, values)。

    唔係 sightings_raw 單行 INSERT 就回 None。
    """
    m = _INSERT_RE.match(line)
    if not m:
        return None
    cols = tuple(c.strip().strip('`') for c in m.group(1).split(','))
    return cols, parse_sql_values(m.group(2))
