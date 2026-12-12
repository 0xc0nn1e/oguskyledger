"""一次性：由 SQL 備份救返已經 prune 咗嘅 raw，寫入 raw 存檔（格式同 src/raw_archive.py）。

用法：
  .venv/bin/python scripts/import_raw_dump_to_archive.py data/passes-recovery-20261201-181200.sql.gz

- 串流讀 gzip SQL，只認 `INSERT INTO sightings_raw ... VALUES (...);`（一行一條 row）。
- 按 UTC 日寫 `data/raw-archive/`，已有檔嘅日子唔覆寫。
- 備份最後一日一定係半截（備份嗰刻截斷），唔寫；嗰日交返 pipeline 由 MySQL 匯出。
- 寫完再同 MySQL 仲有完整 raw 嘅日子逐行逐欄對，有任何唔同就 exit 1。
- 唔會改 MySQL，唔會刪備份檔。
"""

import argparse
import gzip
import json
import sys
from datetime import date, datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / 'src'))

from db import connect  # noqa: E402
from raw_archive import (  # noqa: E402
    COLUMNS, archive_path, day_bounds, day_start, oldest_seen_at, parse_dump_line, utc_day,
    write_day_file,
)


def iter_dump_rows(path):
    """備份入面每條 sightings_raw row（tuple，次序同 COLUMNS）。"""
    # newline='\n'：淨係用 \n 分行；PyMySQL 會將字串入面嘅 \r 寫成 \\r，唔會有裸 CR
    with gzip.open(path, 'rt', encoding='utf-8', newline='\n') as f:
        for lineno, line in enumerate(f, 1):
            if not line.startswith(('INSERT INTO sightings_raw ', 'INSERT INTO `sightings_raw` ')):
                continue
            parsed = parse_dump_line(line)
            if parsed is None:
                raise ValueError(f'第 {lineno} 行唔係單行 INSERT')
            cols, values = parsed
            if sorted(cols) != sorted(COLUMNS) or len(cols) != len(values):
                raise ValueError(f'第 {lineno} 行欄位唔啱：{cols}')
            rec = dict(zip(cols, values))
            yield tuple(rec[c] for c in COLUMNS)


def import_dump(path):
    """寫檔，回 (每日結果, 讀到嘅總行數, 最後一日)。"""
    results = []
    total = 0

    def flush(day, rows):
        if archive_path(day).exists():
            results.append({'day': day.isoformat(), 'rows': len(rows), 'status': 'exists'})
            return
        rows.sort(key=lambda r: (r[1], r[0]))  # 同 export_day 一樣 ORDER BY seen_at, id
        n = write_day_file(day, rows, expected=len(rows))
        results.append({'day': day.isoformat(), 'rows': n, 'status': 'written'})

    current, buf = None, []
    for row in iter_dump_rows(path):
        total += 1
        day = utc_day(row[1])
        if day != current:
            if current is not None:
                if day < current:
                    raise ValueError(f'備份入面 raw 唔係按時間排（{day} 喺 {current} 之後出現）')
                flush(current, buf)
            current, buf = day, []
        buf.append(row)
    return results, total, (current, len(buf))


def _normalise(rec):
    """JSON 讀返嚟嘅 row 同 MySQL row 用同一個比較形式。"""
    raw = rec['raw_json']
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except ValueError:
            pass
    return {**rec, 'raw_json': raw}


def verify_against_db(days):
    """MySQL 仲有完整 raw 嘅日子逐行逐欄對；回 (對過嘅日子, 唔同嘅描述)。"""
    conn = connect()
    checked, problems = [], []
    try:
        oldest = oldest_seen_at(conn)
        cur = conn.cursor()
        for day in days:
            if oldest is None or datetime.fromisoformat(oldest) > day_start(day):
                continue  # MySQL 已經 prune 咗部分，冇得完整對
            cur.execute('SELECT ' + ', '.join(COLUMNS) + ' FROM sightings_raw '
                        'WHERE seen_at >= %s AND seen_at < %s ORDER BY seen_at, id',
                        day_bounds(day))
            db_rows = [_normalise(dict(zip(COLUMNS, r))) for r in cur.fetchall()]
            with gzip.open(archive_path(day), 'rt', encoding='utf-8') as f:
                file_rows = [_normalise(json.loads(line)) for line in f]
            if len(db_rows) != len(file_rows):
                problems.append(f'{day}: 行數 MySQL {len(db_rows)} / 存檔 {len(file_rows)}')
            else:
                bad = sum(1 for a, b in zip(db_rows, file_rows) if a != b)
                if bad:
                    problems.append(f'{day}: {bad} 行內容唔同')
            checked.append(day.isoformat())
    finally:
        conn.close()
    return checked, problems


def main():
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument('dump', type=Path, help='gzip SQL 備份')
    args = ap.parse_args()

    results, total, (last_day, last_rows) = import_dump(args.dump)
    days = [date.fromisoformat(r['day']) for r in results]
    checked, problems = verify_against_db(days)
    written = [r for r in results if r['status'] == 'written']
    print(json.dumps({
        'dump_rows': total,
        'days_written': len(written),
        'rows_written': sum(r['rows'] for r in written),
        'days_existing': [r['day'] for r in results if r['status'] == 'exists'],
        'first_day': results[0]['day'] if results else None,
        'skipped_last_day': {'day': last_day.isoformat() if last_day else None, 'rows': last_rows},
        'verified_days': checked,
        'problems': problems,
        'per_day': {r['day']: r['rows'] for r in results},
    }, ensure_ascii=False, indent=1))
    if problems:
        sys.exit(1)


if __name__ == '__main__':
    main()
