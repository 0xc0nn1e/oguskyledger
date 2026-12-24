"""Django logging → JSON lines（同 data/*.log 其他檔一樣一行一個 JSON，保留中文）。

settings.LOGGING 用。冇呢個之前 DEBUG=False 嘅 500 完全冇記錄：Django 預設只係寄 email
畀 ADMINS，呢度冇設 email，traceback 就咁冇咗。
"""

import json
import logging
from datetime import datetime, timezone

# LogRecord 本身嘅欄位；唔喺呢度嘅就係 logger.xxx(..., extra={...}) 帶入嚟嘅
_STANDARD = set(logging.makeLogRecord({}).__dict__) | {'message', 'asctime', 'request', 'status_code'}


class JsonLineFormatter(logging.Formatter):
    def format(self, record):
        entry = {
            'at': datetime.fromtimestamp(record.created, timezone.utc).isoformat(),
            'level': record.levelname,
            'logger': record.name,
            'message': record.getMessage(),
        }
        # django.request 會附 request 同 status_code。淨係記 method + path：
        # query string 可能有搜尋字、token 之類，唔寫落 log。
        request = getattr(record, 'request', None)
        if hasattr(request, 'path'):
            entry['method'] = getattr(request, 'method', None)
            entry['path'] = request.path
        status = getattr(record, 'status_code', None)
        if status is not None:
            entry['status'] = status
        for key, value in record.__dict__.items():
            if key not in _STANDARD and isinstance(value, (str, int, float, bool, type(None))):
                entry[key] = value
        if record.exc_info:
            entry['traceback'] = self.formatException(record.exc_info)
        return json.dumps(entry, ensure_ascii=False)
