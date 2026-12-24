"""預先計好嘅 JSON 快照：job 原子寫入，web 只讀（同 stats_cache 同一個做法，抽出嚟畀新功能共用）。"""

import json
import os
import tempfile
from pathlib import Path

from django.core.serializers.json import DjangoJSONEncoder


class SnapshotUnavailable(Exception):
    """快照未生成、讀唔到，或者格式／版本唔啱。"""


def write_json_atomic(path, payload):
    """寫去同目錄嘅暫存檔再 `os.replace()`：web 永遠唔會讀到寫咗一半嘅檔，寫唔成舊檔照留。"""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = None
    try:
        with tempfile.NamedTemporaryFile(mode='w', encoding='utf-8', dir=path.parent,
                                         prefix=f'.{path.stem}-', suffix='.tmp', delete=False) as tmp:
            tmp_path = Path(tmp.name)
            json.dump(payload, tmp, cls=DjangoJSONEncoder, ensure_ascii=False, separators=(',', ':'))
            tmp.flush()
            os.fsync(tmp.fileno())
        os.replace(tmp_path, path)
    finally:
        if tmp_path is not None:
            tmp_path.unlink(missing_ok=True)


class JsonFileCache:
    """讀 JSON 快照；檔案 mtime 冇變就重用同一個 process 入面 parse 好嘅 object。"""

    def __init__(self, path, validate):
        self.path = Path(path)
        self._validate = validate       # snapshot → bool
        self._state = None              # (mtime_ns, snapshot)：一次過換，其他 thread 唔會見到新舊溝埋

    def load(self):
        try:
            mtime_ns = self.path.stat().st_mtime_ns
        except OSError as exc:
            raise SnapshotUnavailable(f'{self.path.name} 未生成') from exc
        state = self._state
        if state is not None and state[0] == mtime_ns:
            return state[1]
        try:
            snapshot = json.loads(self.path.read_text(encoding='utf-8'))
        except (OSError, json.JSONDecodeError) as exc:
            raise SnapshotUnavailable(f'{self.path.name} 讀取失敗') from exc
        if not self._validate(snapshot):
            raise SnapshotUnavailable(f'{self.path.name} 格式或版本不符')
        self._state = (mtime_ns, snapshot)
        return snapshot
