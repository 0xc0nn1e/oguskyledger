"""manage.py healthcheck_alert — 監察 ingest feed，超過 1 小時冇 update push 通知。

Diagnose 兩條 path：
  1. MySQL 連到 → SQL `SELECT 1` 正常
  2. tar1090 source URL 通 → HTTP 200 + JSON parse 到 + 入面個 now 唔過期

另外獨立監察（各有自己 dedup）：
  - 原始觀測繼續更新，但 pass 落後超過一小時
  - chromium headless process 堆積
  - gunicorn WORKER TIMEOUT（有 request hang 爆 --timeout）
  - 備份（config 有 backup.dir 先查）：目錄唔見、未有備份、最新一份超過 36 小時
  - raw 存檔（src/raw_archive.py）：未存檔超過 1 日（prune 會停咗刪，raw 喺 MySQL 積）

Push message 例：
  ALERT · feed 無 update 87m · DB ok · tar1090 404
  ALERT · feed 無 update 65m · DB down: 2003 Can't connect
  ALERT · gunicorn worker timeout ×2（pid 1024, 1025）· 有 request hang 爆 30s…
  ALERT · raw 存檔落後 2 日（最舊未存檔 2026-12-10 UTC）· prune 停咗刪…
  ✓ recovered · feed 返來啦（last seen 0m ago）

Dedup：上次 alert < 6 小時前 skip，避免重複轟炸。
State 存喺 data/.healthcheck_state.json。launchd 用 StartInterval=900（15 分鐘）。
"""

import json
import subprocess
import threading
import time
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

from django.conf import settings
from django.core.management.base import BaseCommand
from django.db import DatabaseError, connection

from src import raw_archive
from src.feed_filters import StaleFeedError, check_feed_fresh
from tracking.services import maintenance


STATE_FILE = Path(settings.BASE_DIR) / 'data' / '.healthcheck_state.json'
ERROR_LOG = Path(settings.BASE_DIR) / 'data' / 'django-error.log'
THRESHOLD_MIN = 60       # 超過 60 分鐘冇 ingest 就 alert
DEDUP_HOURS = 6          # 兩個 alert 之間最少 6 小時
CHROME_PROC_ALERT = 30   # chromium headless 超過呢個數就 alert（正常 backfill run 6-12 個）
# Worker timeout 係「事件」唔係「水平」，用短 dedup：一次事故通常爆幾單
# （2026-08-13 十七分鐘內五單），1 小時夠收埋一個 burst，又唔會蓋走下一單事故。
WORKER_TIMEOUT_DEDUP_HOURS = 1
BACKUP_MAX_AGE_HOURS = 36   # daily_maintenance 每日 04:30 備份一次；超過 36 小時即係最少漏咗一日
BACKUP_DEDUP_HOURS = 24
# 網絡碟斷線嗰陣 stat() 可以卡幾分鐘；healthcheck 係 serial job，卡住就連 feed alert 都出唔到
BACKUP_PROBE_SECONDS = 10
# raw 存檔：UTC 每日 00:10 後先會出尋日嘅檔，所以平時最多 1 日未存檔；2 日或以上即係落後
# 超過 1 日。存檔停咗 prune 就唔刪，唔會失資料，但 raw 會喺 MySQL 一路積（約 8 MB／日）。
ARCHIVE_MAX_PENDING_DAYS = 1
ARCHIVE_DEDUP_HOURS = 24


def _read_state():
    if not STATE_FILE.exists():
        return {'last_alert_at': 0.0, 'last_alerted': False}
    try:
        return json.loads(STATE_FILE.read_text())
    except (json.JSONDecodeError, OSError):
        return {'last_alert_at': 0.0, 'last_alerted': False}


def _write_state(state):
    STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
    STATE_FILE.write_text(json.dumps(state))


def _send(message):
    """Push 落 push.connie.hk 用舊 src/notifier.py 嘅 HMAC 簽名。"""
    import sys as _sys
    src_dir = Path(settings.BASE_DIR) / 'src'
    if str(src_dir) not in _sys.path:
        _sys.path.insert(0, str(src_dir))
    from notifier import send_push
    secret = (settings.PLANE_HISTORY.get('push') or {}).get('secret')
    if not secret:
        return None
    return send_push(secret, message)


def _feed_progress():
    """回傳 raw 距今分鐘、pass 落後 raw 分鐘同 DB 錯誤。"""
    try:
        with connection.cursor() as cur:
            cur.execute('SELECT (SELECT MAX(seen_at) FROM sightings_raw), '
                        '(SELECT MAX(last_seen) FROM aircraft_passes)')
            raw_ts, pass_ts = cur.fetchone()
    except Exception as e:
        return None, None, str(e)[:120]
    if not raw_ts:
        return None, None, 'no rows'
    try:
        last_dt = datetime.fromisoformat(raw_ts)
        lag = (last_dt - datetime.fromisoformat(pass_ts)) if pass_ts else None
    except ValueError:
        return None, None, 'invalid timestamp'
    age_sec = (datetime.now(timezone.utc) - last_dt).total_seconds()
    lag_min = max(0, int(lag.total_seconds() / 60)) if lag is not None else None
    return max(0, int(age_sec / 60)), lag_min, None


def _chromium_count():
    """數 chrome-headless-shell process；回 (count, total_rss_mb)，攞唔到回 (None, None)。"""
    try:
        out = subprocess.check_output(['ps', '-axo', 'rss=,comm='], text=True)
        rss = [int(line.split(None, 1)[0]) for line in out.splitlines()
               if 'chrome-headless-shell' in line]
        return len(rss), sum(rss) / 1024
    except Exception:
        return None, None


def _scan_worker_timeouts(state):
    """由上次 offset 掃 django-error.log 新增部分，數 gunicorn WORKER TIMEOUT。

    回 (count, sample_pids, new_offset)。用 byte offset 而唔係每次讀成個檔，
    因為個 log 要大過 50 MB 先會俾 daily_maintenance rotate。

    背景：`WORKER TIMEOUT` 係 arbiter 見到 worker 超過 --timeout 冇 heartbeat 先出，
    之後 3-5 秒補一發 SIGKILL。要同 2026-06-13 嗰批「冇 WORKER TIMEOUT 前置」嘅
    SIGKILL 分開睇——嗰批係 macOS _scproxy fork-safety，已經由 plist 兩個 env 修好。
    所以呢度只數 WORKER TIMEOUT，唔數 SIGKILL，否則會捉錯已修好嘅舊問題。
    """
    try:
        size = ERROR_LOG.stat().st_size
    except OSError:
        return 0, [], state.get('error_log_offset')

    offset = state.get('error_log_offset')
    # 第一次跑：淨係記低而家個位，唔好就住兩個月歷史狂 push。
    if offset is None:
        return 0, [], size
    # 檔案縮咗（daily_maintenance rotate 咗 / 有人清過）→ 由頭再嚟
    if offset > size:
        offset = 0

    try:
        with ERROR_LOG.open('r', encoding='utf-8', errors='replace') as f:
            f.seek(offset)
            new_text = f.read()
            new_offset = f.tell()
    except OSError:
        return 0, [], offset

    hits = [ln for ln in new_text.splitlines() if 'WORKER TIMEOUT' in ln]
    pids = []
    for ln in hits:
        _, _, tail = ln.partition('pid:')
        pid = tail.partition(')')[0].strip()
        if pid:
            pids.append(pid)
    return len(hits), pids, new_offset


def _probe_tar1090():
    """Fetch tar1090 source URL；回 (status, detail_or_None)。

    JSON 讀到但入面個 now 過期（接收機 JSON 凍結）回 stale：ingest 會成輪唔寫入，
    feed 一樣會停，要同「完全連唔到」分開講。
    """
    url = (settings.PLANE_HISTORY.get('source') or {}).get('aircraft_json_url')
    if not url:
        return 'config-missing', 'no aircraft_json_url 喺 config.json'
    try:
        with urllib.request.urlopen(url, timeout=8) as resp:
            payload = json.load(resp)
    except (json.JSONDecodeError, UnicodeDecodeError) as e:
        return 'bad-json', str(e)[:80]
    except urllib.error.HTTPError as e:
        return str(e.code), e.reason
    except Exception as e:
        return 'unreachable', str(e)[:80]
    try:
        check_feed_fresh(payload, time.time())
    except StaleFeedError as e:
        return 'stale', str(e)[:80]
    return 'ok', None


def _backup_problem(now_t):
    """config 有 backup.dir 先查；回問題描述，冇問題（或者未啟用）回 None。

    喺 daemon thread 度查，最多等 BACKUP_PROBE_SECONDS：NAS 斷線時 stat() 可以卡好耐。
    """
    cfg = maintenance.backup_settings(settings.PLANE_HISTORY)
    if not cfg['dir']:
        return None
    found = {}

    def probe():
        try:
            target = Path(cfg['dir'])
            if not target.is_dir():
                found['problem'] = f'備份目錄唔見咗：{target}（外置碟 / NAS 冇掛？）'
                return
            files = maintenance.backup_files(target)
            if not files:
                found['problem'] = '備份目錄入面未有備份'
                return
            age_h = (now_t - maintenance.backup_time(files[-1].name).timestamp()) / 3600
            if age_h > BACKUP_MAX_AGE_HOURS:
                found['problem'] = f'最新備份已經係 {age_h:.0f} 小時前（{files[-1].name}）'
        except (OSError, ValueError) as e:   # ValueError：檔名格式啱但日期唔存在
            found['problem'] = f'讀唔到備份目錄：{e}'

    worker = threading.Thread(target=probe, daemon=True)
    worker.start()
    worker.join(BACKUP_PROBE_SECONDS)
    if worker.is_alive():
        return f'備份目錄 {BACKUP_PROBE_SECONDS} 秒都冇回應（NAS 斷線？）'
    return found.get('problem')


def _archive_problem(oldest, archived, now):
    """raw 存檔落後超過 ARCHIVE_MAX_PENDING_DAYS 日就回問題描述，否則 None。

    oldest：MySQL 最舊 raw 嘅 seen_at；archived：已存檔嘅 UTC 日（set of date）。
    """
    pending = raw_archive.days_to_export(oldest, archived, now)
    if len(pending) <= ARCHIVE_MAX_PENDING_DAYS:
        return None
    return (f'raw 存檔落後 {len(pending)} 日（最舊未存檔 {pending[0].isoformat()} UTC）'
            f'· prune 停咗刪，raw 喺 MySQL 積緊 · 查 django-ingest.log 嘅 archive_raw')


def _archive_check(now):
    """讀 MySQL 最舊 raw 同存檔目錄再判斷。DB 讀唔到由 feed alert 報，呢度唔重複報。"""
    try:
        oldest = raw_archive.oldest_seen_at(connection)
    except DatabaseError:
        return None
    try:
        archived = raw_archive.archived_days()
    except OSError as e:
        return f'讀唔到 raw 存檔目錄：{e}'
    return _archive_problem(oldest, archived, now)


class Command(BaseCommand):
    help = 'Push 通知如果 ingest feed 停咗超過 1 小時。'

    def _flag_alert(self, state, key, problem, now_t, dedup_hours):
        """獨立 alert 共用嘅 flag + dedup，做法同 chromium alert 一樣。

        problem 係 None 即係正常，清走 flag。有問題嘅話，新事故即刻 push，持續有問題就
        每 dedup_hours 先再 push 一次。送到（2xx）先記低，送唔到下個 cycle（15 分鐘後）重試。
        state 由 caller 寫返落檔。
        """
        flag, last = f'{key}_alerted', f'{key}_last_alert_at'
        if problem is None:
            if state.pop(flag, None):
                state.pop(last, None)
                self.stdout.write(f'{key} 回復正常')
            return
        self.stdout.write(self.style.WARNING(f'{key}: {problem}'))
        if state.get(flag) and (now_t - state.get(last, 0.0)) / 3600 < dedup_hours:
            return
        status = _send(f'ALERT · {problem}')
        if status and 200 <= status < 300:
            state.update({flag: True, last: now_t})
        else:
            self.stdout.write(self.style.ERROR(f'{key} alert push failed (status={status})'))

    def handle(self, *args, **opts):
        age_min, pass_lag, db_err = _feed_progress()
        state = _read_state()
        now_t = time.time()

        # Chromium 堆積 check：browser_bulk_backfill 漏 page 嗰陣 renderer 會
        # 愈積愈多（試過 59 個食 5.6GB），獨立 dedup，唔影響下面 feed alert。
        # 跌返落正常水平就靜靜哋 reset flag——每次 run 完自然回落，唔使 push recovery
        n_chrome, chrome_mb = _chromium_count()
        if n_chrome is not None:
            if n_chrome > CHROME_PROC_ALERT:
                hours_since = (now_t - state.get('chromium_last_alert_at', 0.0)) / 3600
                # 同 feed alert 一樣用 flag + dedup：回落過先算新事故，
                # 新事故即刻嗌；持續超標就 6 小時先嗌一次
                if not state.get('chromium_alerted', False) or hours_since >= DEDUP_HOURS:
                    push_status = _send(f'ALERT · chromium headless {n_chrome} 個 process（{chrome_mb:.0f} MB）· 疑似 backfill renderer 堆積')
                    # 送到（2xx）先 mark，否則下個 cycle（15 分鐘後）重試
                    if push_status and 200 <= push_status < 300:
                        state.update({'chromium_last_alert_at': now_t, 'chromium_alerted': True})
                        _write_state(state)
                    else:
                        self.stdout.write(self.style.ERROR(f'chromium alert push failed (status={push_status})'))
                self.stdout.write(self.style.WARNING(f'chromium {n_chrome} procs ({chrome_mb:.0f} MB) > {CHROME_PROC_ALERT}'))
            else:
                if state.get('chromium_alerted', False):
                    state['chromium_alerted'] = False
                    _write_state(state)
                self.stdout.write(f'chromium ok ({n_chrome} procs)')

        # Gunicorn worker timeout check：有 request hang 足 --timeout（30s）就 alert。
        # 獨立 dedup，同下面 feed alert 冇關；一定要喺 feed 嗰堆 early return 之前跑。
        n_timeouts, timeout_pids, new_offset = _scan_worker_timeouts(state)
        commit_offset = True
        if n_timeouts:
            hours_since = (now_t - state.get('worker_timeout_last_alert_at', 0.0)) / 3600
            if hours_since >= WORKER_TIMEOUT_DEDUP_HOURS:
                pid_str = ', '.join(timeout_pids[:5]) or '?'
                push_status = _send(
                    f'ALERT · gunicorn worker timeout ×{n_timeouts}（pid {pid_str}）'
                    f'· 有 request hang 爆 30s，查 django-access.log 尾二欄（微秒）')
                if push_status and 200 <= push_status < 300:
                    state['worker_timeout_last_alert_at'] = now_t
                else:
                    # 送唔到就唔好推進 offset，下個 cycle（15 分鐘後）連呢批一齊重試
                    commit_offset = False
                    self.stdout.write(self.style.ERROR(
                        f'worker timeout alert push failed (status={push_status})'))
            self.stdout.write(self.style.WARNING(f'worker timeout ×{n_timeouts} 新增'))
        else:
            self.stdout.write('worker timeout 冇新增')
        if commit_offset and new_offset is not None and new_offset != state.get('error_log_offset'):
            state['error_log_offset'] = new_offset

        # 備份 check：外置碟 / NAS 冇掛、或者備份停咗，獨立 dedup 24 小時
        self._flag_alert(state, 'backup', _backup_problem(now_t), now_t, BACKUP_DEDUP_HOURS)
        # raw 存檔 check：落後超過 1 日，獨立 dedup 24 小時
        self._flag_alert(state, 'archive', _archive_check(datetime.now(timezone.utc)), now_t,
                         ARCHIVE_DEDUP_HOURS)

        if db_err is None and age_min < THRESHOLD_MIN:
            if pass_lag is not None and pass_lag < THRESHOLD_MIN:
                state.pop('pass_last_alert_at', None)
            elif now_t - state.get('pass_last_alert_at', 0) >= DEDUP_HOURS * 3600:
                detail = '未有 pass' if pass_lag is None else f'pass 落後 {pass_lag} 分鐘'
                msg = f'原始觀測持續更新，但{detail}，請檢查 build_passes'
                self.stderr.write(self.style.WARNING(msg))
                status = _send(msg)
                if status and 200 <= status < 300:
                    state['pass_last_alert_at'] = now_t
        _write_state(state)

        # Recovery case：之前 alert 過，而家 feed 返來
        if state['last_alerted'] and age_min is not None and age_min < THRESHOLD_MIN:
            _send(f'✓ recovered · feed 返來啦（last seen {age_min}m ago）')
            state.update({'last_alert_at': now_t, 'last_alerted': False})
            _write_state(state)
            self.stdout.write(self.style.SUCCESS(f'recovered, last seen {age_min}m ago'))
            return

        # 正常 case：唔需要 alert
        if db_err is None and age_min is not None and age_min < THRESHOLD_MIN:
            self.stdout.write(f'ok, last seen {age_min}m ago')
            return

        # 需要 alert：dedup check
        hours_since_last = (now_t - state['last_alert_at']) / 3600
        if state['last_alerted'] and hours_since_last < DEDUP_HOURS:
            self.stdout.write(f'skip alert (last alert {hours_since_last:.1f}h ago, dedup={DEDUP_HOURS}h)')
            return

        # Diagnose：DB 同 tar1090 各跑一次
        db_status = 'down: ' + db_err if db_err else 'ok'
        tar_status, tar_detail = _probe_tar1090()
        tar_str = tar_status + (f' ({tar_detail})' if tar_detail and tar_status != 'ok' else '')

        if age_min is None:
            age_str = 'unknown'
        else:
            age_str = f'{age_min}m'

        msg = f'ALERT · feed 無 update {age_str} · DB {db_status} · tar1090 {tar_str}'
        status = _send(msg)
        # 同 chromium alert 一樣：送到（2xx）先 mark，失敗下個 cycle 重試
        if status and 200 <= status < 300:
            state.update({'last_alert_at': now_t, 'last_alerted': True})
            _write_state(state)
            self.stdout.write(self.style.WARNING(f'alert sent: {msg} (push status={status})'))
        else:
            self.stdout.write(self.style.ERROR(f'alert push failed: {msg} (push status={status})'))
