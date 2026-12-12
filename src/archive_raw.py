"""Pipeline step：將已完結嘅 UTC 日 sightings_raw 匯出做存檔（格式睇 src/raw_archive.py）。

每輪最多匯出 MAX_DAYS_PER_RUN 日，第一次開或者停機後分幾輪追。要行喺 prune_raw.py
之前：prune 會避開未存檔嘅日子，所以存檔失敗只會令 raw 喺 MySQL 遲啲先刪，唔會失資料。
"""

import json
from datetime import datetime, timezone

from db import connect
from raw_archive import MAX_DAYS_PER_RUN, archived_days, days_to_export, export_day, oldest_seen_at

now = datetime.now(timezone.utc)
conn = connect()
exported = []
try:
    pending = days_to_export(oldest_seen_at(conn), archived_days(), now)
    for day in pending[:MAX_DAYS_PER_RUN]:
        exported.append({'day': day.isoformat(), 'rows': export_day(conn, day)})
finally:
    conn.close()
print(json.dumps({'archived': exported, 'pending_days': len(pending) - len(exported)},
                 ensure_ascii=False))
