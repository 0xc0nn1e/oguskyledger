"""接收機頁面查詢嘅重試節奏（browser_bulk_backfill 用，純 stdlib、冇 DB）。

有啲機喺接收機資料庫永遠查唔齊（冇登記、冇機型）。以前每 3 分鐘重開一次頁面查足成日
（實測一架機一日查過千次），仲要每輪都起一次 Chromium。而家記低每架機查過幾多次，
查唔齊就愈隔愈耐先再查。
"""

import json
import os
import tempfile
import time


class LookupAttempts:
    """檔案內容：`{hex: [查過幾多次, 最後一次 epoch 秒]}`。"""

    # 頭兩次照下一輪再試（頁面有時未載完就讀），第三次隔 30 分鐘，之後每 6 個鐘
    waits = (0, 0, 30 * 60)
    max_wait = 6 * 3600
    keep_seconds = 7 * 86400

    def __init__(self, path):
        self.path = path
        try:
            data = json.loads(path.read_text(encoding='utf-8'))
        except (OSError, ValueError):
            data = {}
        self.data = {}
        if isinstance(data, dict):
            for key, value in data.items():
                try:
                    self.data[str(key)] = (int(value[0]), float(value[1]))
                except (TypeError, ValueError, IndexError):
                    continue

    def retry_in(self, icao, now=None):
        """仲要等幾多秒先再查；未查過或者夠鐘回 0。"""
        entry = self.data.get(icao)
        if entry is None:
            return 0
        count, last = entry
        wait = self.waits[count] if count < len(self.waits) else self.max_wait
        return max(0, wait - ((time.time() if now is None else now) - last))

    def due(self, icao, now=None):
        return self.retry_in(icao, now) <= 0

    def record(self, icao, now=None):
        count = self.data.get(icao, (0, 0.0))[0]
        self.data[icao] = (count + 1, time.time() if now is None else now)

    def save(self, now=None):
        """寫返落檔（先寫暫存檔再換），順手清走太耐冇再查嘅機。"""
        cutoff = (time.time() if now is None else now) - self.keep_seconds
        self.data = {k: v for k, v in self.data.items() if v[1] >= cutoff}
        fd, tmp = tempfile.mkstemp(dir=str(self.path.parent), prefix=self.path.name + '.')
        try:
            with os.fdopen(fd, 'w', encoding='utf-8') as f:
                json.dump({k: list(v) for k, v in sorted(self.data.items())}, f)
            os.replace(tmp, self.path)
        except BaseException:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            raise
