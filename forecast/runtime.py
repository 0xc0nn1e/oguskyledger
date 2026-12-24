"""forecast job 共用：路徑、唯讀 DB、原子寫檔、鎖、log。"""

import fcntl
import json
import os
import sys
import tempfile
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
ML_DIR = ROOT / 'data' / 'ml'
# VRS standing-data 嘅 clone（`manage.py import_vrs_routes` 每日更新）；估目的地要讀佢嘅航線同機場
VRS_DIR = ROOT / 'data' / 'vrs-standing-data'
# 單一查詢最多行幾耐（毫秒）：job 只做細查詢，行到咁耐即係 DB 有事，寧願今轉放棄。
MAX_QUERY_MS = 20000


def connect_ro():
    """MySQL 唯讀連線（設定同其他 script 一樣由 src/config.json 讀）。

    成個 session 設做 read-only：呢個 job 寫唔到 DB，寫錯 SQL 都只會報錯。
    """
    if str(ROOT) not in sys.path:
        sys.path.insert(0, str(ROOT))
    from src.db import connect
    conn = connect()
    with conn.cursor() as cur:
        cur.execute('SET SESSION TRANSACTION READ ONLY')
        cur.execute(f'SET SESSION MAX_EXECUTION_TIME={MAX_QUERY_MS}')
    return conn


def receiver():
    """接收機位置 `(lat, lon)`，由 src/config.json 讀；冇設定就回 None。

    只可以喺計算入面用：唔好 log，亦唔好寫入任何輸出檔。
    """
    position = (read_json(ROOT / 'src' / 'config.json') or {}).get('receiver') or {}
    try:
        return float(position['lat']), float(position['lon'])
    except (KeyError, TypeError, ValueError):
        return None


def parse_ts(value):
    """DB 嘅 ISO 時間字串 → epoch 秒。"""
    return datetime.fromisoformat(value).timestamp()


def seen_bound(ts):
    """epoch 秒 → 同 `sightings_raw.seen_at` 比較用嘅界線，一定帶 6 位微秒。

    `seen_at` 係字串欄，個 collation 將 `.` 排喺 `+` 前面：冇微秒嘅界線會令每日第一秒嘅 row
    判錯邊（同 `src/raw_archive.iso_bound()` 一樣嘅做法）。
    """
    return datetime.fromtimestamp(ts, timezone.utc).isoformat(timespec='microseconds')


def iso(ts):
    """epoch 秒 → UTC ISO 字串（秒）。None 照回 None。"""
    if ts is None:
        return None
    return datetime.fromtimestamp(ts, timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')


def read_json(path, default=None):
    """讀 JSON；冇檔或者壞咗就回 default（job 之後會重建）。"""
    try:
        return json.loads(Path(path).read_text(encoding='utf-8'))
    except (OSError, ValueError):
        return default


def write_json_atomic(path, obj):
    """同目錄暫存檔 → fsync → os.replace()：讀嗰邊永遠唔會見到寫咗一半嘅檔。"""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f'.{path.name}-', suffix='.tmp')
    try:
        with os.fdopen(fd, 'w', encoding='utf-8') as fh:
            json.dump(obj, fh, ensure_ascii=False, separators=(',', ':'))
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def append_jsonl(path, obj):
    """只加唔改嘅紀錄檔：一行一個 JSON。"""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, 'a', encoding='utf-8') as fh:
        fh.write(json.dumps(obj, ensure_ascii=False, separators=(',', ':')) + '\n')


def read_jsonl(path):
    """讀 append_jsonl 寫嘅檔；壞行（例如寫到一半停電）跳過。"""
    rows = []
    try:
        with open(path, encoding='utf-8') as fh:
            for line in fh:
                try:
                    rows.append(json.loads(line))
                except ValueError:
                    continue
    except OSError:
        pass
    return rows


@contextmanager
def single_instance(ml_dir=None):
    """攞唔到鎖就 yield False：launchd 同人手同時跑嗰陣，後嚟嗰個乜都唔做。"""
    lock_dir = Path(ml_dir or ML_DIR)
    lock_dir.mkdir(parents=True, exist_ok=True)
    with open(lock_dir / '.lock', 'w') as fh:
        try:
            fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            yield False
            return
        yield True


def log(event, **fields):
    """一行 JSON 落 stdout（launchd 會寫入 data/forecast.log）。"""
    record = {'ts': datetime.now(timezone.utc).isoformat(timespec='seconds'), 'event': event, **fields}
    print(json.dumps(record, ensure_ascii=False), flush=True)
