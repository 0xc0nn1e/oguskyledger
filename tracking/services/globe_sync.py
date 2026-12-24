"""將接收機嘅 `globe_history` heatmap 檔抄落本機鏡像（HTTP、對接收機唯讀；冇 Django import）。

- 可以隨時中斷再續：一個 slot 搞掂咗（有檔，或者記低咗接收機本身冇）就唔會再問。
- 逐個檔驗完（gzip CRC、16 byte 記錄、時間片屬於嗰個半小時）先落地；落咗地嘅檔永遠唔覆寫。
- 由新到舊：每晚先攞啱啱出嘅檔，剩低嘅請求額度先用嚟向後補歷史。
- 有限速（預設每秒 3 個、硬上限 5 個）、每次有請求數同時間上限。
- 任何輸出／錯誤訊息都冇接收機嘅 host 同座標。

鏡像佈局同狀態檔睇 `globe_history.py`，格式睇 `globe_heatmap.py`。
"""

import contextlib
import fcntl
import gzip
import http.client
import time
from datetime import date, datetime, timedelta
from urllib.parse import urlsplit

from tracking.services import globe_heatmap, globe_history
from tracking.services.globe_heatmap import GZIP_MAGIC, HeatmapFormatError
from tracking.services.globe_history import ABSENT_AFTER, SETTLE, SLOT, UTC

DEFAULTS = {
    'enabled': False,           # 每晚 maintenance 要唔要抄
    'base_url': '',             # 留空 = 由 source.aircraft_json_url 推（…/globe_history/）
    'start_date': '2026-04-01',  # 向後補到邊日為止
    'rate_per_sec': 3.0,
    'max_requests': 3000,       # 一次最多幾多個請求（0 = 唔限，但仍然受 MAX_RUN_SECONDS 管）
    'alert': False,             # 鏡像落後要唔要 push（healthcheck_alert）
    'track_source': 'auto',     # 航跡來源：auto / fallback / off（睇 tracks.py）
    'public': False,            # 未登入訪客睇唔睇得到由鏡像嚟嘅舊航跡
}
TRACK_SOURCES = ('auto', 'fallback', 'off')
MAX_RATE = 5.0
TIMEOUT = 10
MAX_BODY = 5 * 1024 * 1024
MAX_CONSECUTIVE_ERRORS = 5
MAX_RUN_SECONDS = 1800
SAVE_EVERY = 200
USER_AGENT = 'plane-history-mirror'


def derive_base(aircraft_json_url):
    """`…/data/aircraft.json` → `…/globe_history/`；唔係呢個樣就回空字串。"""
    head, sep, tail = (aircraft_json_url or '').rpartition('/data/')
    if not sep or tail != 'aircraft.json':
        return ''
    return head + '/globe_history/'


def mirror_settings(plane_history):
    """`config.json` 嘅 `globe_history` block 併埋預設值，順手將數值夾返入合理範圍。"""
    block = (plane_history or {}).get('globe_history') or {}
    cfg = {key: block.get(key, default) for key, default in DEFAULTS.items()}
    for key in ('enabled', 'alert', 'public'):
        cfg[key] = cfg[key] is True
    try:
        rate = float(cfg['rate_per_sec'])
    except (TypeError, ValueError):
        rate = DEFAULTS['rate_per_sec']
    cfg['rate_per_sec'] = min(rate, MAX_RATE) if rate > 0 else DEFAULTS['rate_per_sec']
    try:
        cfg['max_requests'] = max(0, int(cfg['max_requests']))
    except (TypeError, ValueError):
        cfg['max_requests'] = DEFAULTS['max_requests']
    try:
        cfg['start_date'] = date.fromisoformat(str(cfg['start_date']))
    except ValueError:
        cfg['start_date'] = date.fromisoformat(DEFAULTS['start_date'])
    if cfg['track_source'] not in TRACK_SOURCES:
        cfg['track_source'] = DEFAULTS['track_source']
    base = cfg['base_url'] if isinstance(cfg['base_url'], str) else ''
    cfg['base_url'] = base.strip() or derive_base(((plane_history or {}).get('source') or {}).get('aircraft_json_url'))
    return cfg


class FetchError(Exception):
    """攞檔失敗。`kind` 淨係錯誤類型（類名／errno／HTTP 狀態），永遠冇 URL 同 host。"""

    def __init__(self, kind):
        super().__init__(kind)
        self.kind = kind


def _error_kind(exc):
    code = getattr(exc, 'errno', None)
    return f'{type(exc).__name__}({code})' if isinstance(code, int) else type(exc).__name__


class Fetcher:
    """一條 keep-alive 連線順序攞檔；唔跟 redirect。`fetcher(day, slot)` → `(status, body, headers)`。"""

    def __init__(self, base_url, timeout=TIMEOUT):
        try:
            parts = urlsplit(base_url or '')
            port = parts.port
        except ValueError:
            raise FetchError('bad_base_url') from None
        if parts.scheme not in ('http', 'https') or not parts.hostname:
            raise FetchError('bad_base_url')
        self._connect = http.client.HTTPSConnection if parts.scheme == 'https' else http.client.HTTPConnection
        self._host, self._port, self._timeout = parts.hostname, port, timeout
        self._prefix = parts.path if parts.path.endswith('/') else parts.path + '/'
        self._conn = None

    def close(self):
        conn, self._conn = self._conn, None
        if conn is not None:
            with contextlib.suppress(Exception):
                conn.close()

    def __call__(self, day, slot):
        path = f'{self._prefix}{day:%Y/%m/%d}/heatmap/{slot:02d}.bin.ttf'
        for retried in (False, True):
            reused = self._conn is not None
            try:
                if self._conn is None:
                    self._conn = self._connect(self._host, self._port, timeout=self._timeout)
                self._conn.request('GET', path, headers={'Accept-Encoding': 'gzip', 'User-Agent': USER_AGENT})
                resp = self._conn.getresponse()
                body = resp.read(MAX_BODY + 1)
                headers = {'content-encoding': resp.getheader('Content-Encoding') or '',
                           'content-type': resp.getheader('Content-Type') or ''}
                status = resp.status
            except (http.client.HTTPException, OSError) as exc:
                self.close()
                # 舊 keep-alive 連線俾對面閂咗係正常：開新連線再試一次；新連線都唔得先當錯
                if reused and not retried:
                    continue
                raise FetchError(_error_kind(exc)) from None
            if len(body) > MAX_BODY:
                self.close()
                raise FetchError('too_large')
            return status, body, headers
        raise FetchError('retry_exhausted')    # pragma: no cover（上面個 loop 一定 return 或者 raise）


@contextlib.contextmanager
def _sync_lock(root):
    """攞到 lock yield True；另一個 sync 行緊就 yield False。"""
    root.mkdir(parents=True, exist_ok=True)
    with open(root / globe_history.LOCK_NAME, 'a+') as fh:
        try:
            fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            yield False
            return
        try:
            yield True
        finally:
            fcntl.flock(fh, fcntl.LOCK_UN)


def validated_body(body, slot_start_ts):
    """驗一個下載返嚟嘅 slot，回要寫入鏡像嘅 gzip bytes；唔合格 raise `HeatmapFormatError`。

    正常係原封不動寫返個 body。兩種伺服器設定都頂得住：已經幫手解壓（body 唔係 gzip）就自己壓返；
    壓多咗一層就拆走外面嗰層。鏡像入面一律係「gzip 包住 16 byte 記錄」。
    """
    if body[:2] != GZIP_MAGIC:
        raw, stored = body, None
    else:
        raw, stored = globe_heatmap.inflate(body), body
        if raw[:2] == GZIP_MAGIC:
            raw, stored = globe_heatmap.inflate(raw), raw
    globe_heatmap.check_length(raw)
    globe_heatmap.check_slot(raw, slot_start_ts)
    return stored if stored is not None else gzip.compress(raw, 9, mtime=0)


def _mark_absent(state, day, slot):
    slots = set(state['absent'].get(day.isoformat()) or ())
    slots.add(slot)
    state['absent'][day.isoformat()] = sorted(slots)


def _is_old(now, day, slot):
    """slot 完結咗超過 `ABSENT_AFTER`：呢個時候仲攞唔到／唔合格，就當以後都係咁。"""
    return now - (globe_history.slot_start(day, slot) + SLOT) >= ABSENT_AFTER


def sync(cfg, *, now=None, root=None, fetch=None, sleep=time.sleep, clock=time.monotonic,
         max_requests=None, retry_bad=False):
    """抄一轉。回統計 dict；另一個 sync 行緊就回 `{'skipped': …}`。寫檔失敗（`OSError`）會向上拋。"""
    root = globe_history.MIRROR_DIR if root is None else root
    now = now or datetime.now(UTC)
    limit = cfg['max_requests'] if max_requests is None else max_requests
    interval = 1.0 / min(cfg['rate_per_sec'], MAX_RATE)
    stats = {'requests': 0, 'downloaded': 0, 'bytes': 0, 'absent': 0, 'pending': 0, 'errors': 0, 'bad': 0,
             'stopped': None, 'aborted': None}
    with _sync_lock(root) as locked:
        if not locked:
            return {'skipped': '另一個 sync 行緊'}
        started = clock()
        state = globe_history.load_state(root)
        globe_history.cleanup_tmp(root)
        own_fetch = fetch is None
        try:
            if own_fetch:
                try:
                    fetch = Fetcher(cfg['base_url'])
                except FetchError as exc:
                    stats['aborted'] = exc.kind
                    return _finish(stats, state, root, now, clock() - started)
            consecutive = 0
            last_request = None
            for day, slot in globe_history.plan_slots(now, cfg['start_date'], state, root, retry_bad):
                if limit and stats['requests'] >= limit:
                    stats['stopped'] = 'max_requests'
                    break
                if clock() - started >= MAX_RUN_SECONDS:
                    stats['stopped'] = 'max_seconds'
                    break
                if last_request is not None:
                    wait = interval - (clock() - last_request)
                    if wait > 0:
                        sleep(wait)
                last_request = clock()
                stats['requests'] += 1
                error = None
                try:
                    status, body, _headers = fetch(day, slot)
                except FetchError as exc:
                    error = exc.kind
                else:
                    if status == 200:
                        _store(stats, state, root, now, day, slot, body, retry_bad)
                    elif status == 404:
                        if _is_old(now, day, slot):
                            _mark_absent(state, day, slot)
                            stats['absent'] += 1
                        else:
                            stats['pending'] += 1
                    else:
                        error = f'HTTP {status}'
                if error is None:
                    consecutive = 0
                else:
                    stats['errors'] += 1
                    consecutive += 1
                    if consecutive >= MAX_CONSECUTIVE_ERRORS:
                        stats['aborted'] = error
                        break
                if stats['requests'] % SAVE_EVERY == 0:
                    globe_history.save_state(state, root)
        finally:
            if own_fetch and fetch is not None:
                fetch.close()
        return _finish(stats, state, root, now, clock() - started)


def _store(stats, state, root, now, day, slot, body, retry_bad):
    try:
        stored = validated_body(body, globe_history.slot_start(day, slot).timestamp())
    except HeatmapFormatError as exc:
        stats['bad'] += 1
        if _is_old(now, day, slot):
            state['bad'].setdefault(day.isoformat(), {})[str(slot)] = str(exc)
        return
    globe_history.write_slot(day, slot, stored, root)
    stats['downloaded'] += 1
    stats['bytes'] += len(stored)
    if retry_bad:
        entry = state['bad'].get(day.isoformat()) or {}
        if entry.pop(str(slot), None) is not None and not entry:
            state['bad'].pop(day.isoformat(), None)


def _finish(stats, state, root, now, seconds):
    first, newest_end, days, files = globe_history.mirror_extent(root)
    state['first_day'] = first.isoformat() if first else None
    state['newest_end'] = newest_end.isoformat() if newest_end else None
    if not stats['errors'] and not stats['aborted']:
        state['last_ok_at'] = now.isoformat()
    stats['seconds'] = round(seconds, 1)
    state['last_run'] = {'at': now.isoformat(), **stats}
    globe_history.save_state(state, root)
    return {**stats, 'first_day': state['first_day'], 'newest_end': state['newest_end'],
            'days': days, 'files': files}


def probe(cfg, *, now=None, fetch=None):
    """唯讀檢查接收機嘅 heatmap 檔啱唔啱預期（唔寫任何檔）。

    攞最新一個應該已經出咗嘅 slot、尋日嘅 slot 00 同 24，逐個驗；另外攞一個未來（一定冇）嘅 slot，
    睇接收機對冇嘅檔回咩 status（sync 靠 404 分辨「冇」同「出錯」）。
    """
    now = now or datetime.now(UTC)
    result = {'reachable': False, 'error': None, 'samples': [], 'missing_status': None}
    newest = now - SETTLE - SLOT
    yesterday = (now - timedelta(days=1)).date()
    targets = [globe_history.slot_of(newest), (yesterday, 0), (yesterday, 24)]
    own_fetch = fetch is None
    try:
        if own_fetch:
            fetch = Fetcher(cfg['base_url'])
        for day, slot in targets:
            status, body, headers = fetch(day, slot)
            result['reachable'] = True
            sample = {'slot': f'{day.isoformat()}/{slot:02d}', 'status': status, 'bytes': len(body),
                      'gzip': body[:2] == GZIP_MAGIC, 'content_encoding': headers.get('content-encoding', '')}
            if status == 200:
                try:
                    stored = validated_body(body, globe_history.slot_start(day, slot).timestamp())
                    info = globe_heatmap.summary(globe_heatmap.gunzip(stored))
                    sample.update(ok=True, **{k: info[k] for k in (
                        'entries', 'index', 'index_errors', 'slices', 'positions', 'infos', 'aircraft',
                        'interval_ms', 'addrtypes')})
                except HeatmapFormatError as exc:
                    sample.update(ok=False, problem=str(exc))
            result['samples'].append(sample)
        future = (now + timedelta(days=2)).date()
        result['missing_status'] = fetch(future, 47)[0]
    except FetchError as exc:
        result['error'] = exc.kind
    finally:
        if own_fetch and fetch is not None:
            fetch.close()
    return result
