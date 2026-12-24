"""Pipeline step：將已完結嘅 UTC 日 sightings_raw 匯出做存檔（格式睇 src/raw_archive.py）。

每輪最多匯出 MAX_DAYS_PER_RUN 日，第一次開或者停機後分幾輪追。要行喺 prune_raw.py
之前：prune 會避開未存檔嘅日子，所以存檔失敗只會令 raw 喺 MySQL 遲啲先刪，唔會失資料。
"""

import json
from datetime import datetime, timezone

from db import connect
from gap_fill import days_waiting_fill
from raw_archive import MAX_DAYS_PER_RUN, archived_days, days_to_export, export_day, oldest_seen_at

now = datetime.now(timezone.utc)
# gap_fill.py 仲有缺口未補完嘅日子暫時唔匯出：存檔寫咗就唔會再改，遲啲補入嚟嘅 raw 會漏咗。
# gap_fill 嘅 state 過咗 9 個鐘就當無效，所以最多遲半日；prune 唔會刪未存檔嘅日子。
held = days_waiting_fill(now)
conn = connect()
exported = []
try:
    pending = [day for day in days_to_export(oldest_seen_at(conn), archived_days(), now) if day not in held]
    for day in pending[:MAX_DAYS_PER_RUN]:
        exported.append({'day': day.isoformat(), 'rows': export_day(conn, day)})
finally:
    conn.close()
summary = {'archived': exported, 'pending_days': len(pending) - len(exported)}
if held:
    summary['held_for_gap_fill'] = sorted(day.isoformat() for day in held)
print(json.dumps(summary, ensure_ascii=False))
