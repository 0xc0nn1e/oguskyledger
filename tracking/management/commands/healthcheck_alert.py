"""manage.py healthcheck_alert — 監察 ingest feed，超過 1 小時冇 update push 通知。

Diagnose 兩條 path：
  1. MySQL 連到 → SQL `SELECT 1` 正常
  2. tar1090 source URL 通 → HTTP 200 + JSON parse 到 + 入面個 now 唔過期

另外獨立監察（各有自己 dedup）：
  - 原始觀測繼續更新，但 pass 落後超過一小時
  - chromium headless process 堆積
  - gunicorn WORKER TIMEOUT（有 request hang 爆 --timeout）
  - 備份（config 有 backup.dir 先查）：目錄唔見、未有備份、最新一份超過 36 小時
  - 部機以外嘅備份（config 有 backup.external_marker 先查）：太耐冇成功；兩樣都冇設定就每星期提一次
  - 還原演習（有備份先查）：未做過、上次失敗、或者超過 backup.drill_max_age_days 日冇做，每星期提一次
  - raw 存檔（src/raw_archive.py）：未存檔超過 1 日（prune 會停咗刪，raw 喺 MySQL 積）
  - 統計 cache（data/stats-cache.json）：唔見咗、版本唔啱、超過 3 小時冇更新
  - 磁碟空間：部機，同 MySQL container 入面
  - backfill job：30 分鐘冇一轉行得完，或者連續幾轉全部查詢失敗
  - 網站 log（data/django-app.log）：新嘅 500、登入錯太多次俾鎖
  - 補缺口（src/gap_fill.py）：自我檢查連續失敗，即係 ingest 斷咗都補唔返
  - 接收機歷史鏡像（data/globe_history/；config `globe_history.alert` 開咗先查）：連續兩晚冇抄到新檔
  - forecast job（config `forecast.enabled` 開咗先查）：health.json 超過一個鐘冇更新
  - 接收健康度（config `forecast.reception_alert` 開咗先推）：row 照入但常客少咗好多，
    即係「60 分鐘冇 row」睇唔到嗰種收訊差；回復會再推一次。規則喺 forecast/health.py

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
import shutil
import subprocess
import threading
import time
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path

from django.conf import settings
from django.core.management.base import BaseCommand
from django.db import DatabaseError, connection

from src import gap_fill, raw_archive
from src.feed_filters import StaleFeedError, check_feed_fresh
from tracking.services import (
    forecast_cache,
    globe_history,
    globe_sync,
    maintenance,
    restore_drill,
    stats_cache,
)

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
# 呢個 job 每 15 分鐘一轉。上次行同今次相隔超過兩轉 = 部機熄過 / 未登入 / 瞓咗；啱啱返嚟嗰轉
# 其他 job（RunAtLoad）可能仲未行完第一次，「太耐冇更新」嗰類 check 等下一轉先做，費事一開機就嗌。
RUN_INTERVAL_SECONDS = 900
RESUME_GRACE_SECONDS = 600
# 統計 cache 每小時重算一次；3 小時冇更新 = 最少連續漏咗兩次
STATS_CACHE_MAX_AGE_HOURS = 3
STATS_CACHE_DEDUP_HOURS = 6
# 磁碟：部機（data/ 所在）同 MySQL container 入面（Docker VM 自己一個磁碟，同部機分開計）
DISK_MIN_FREE_GB = 20
MYSQL_DISK_MIN_FREE_GB = 5
DISK_DEDUP_HOURS = 24
DOCKER_PROBE_SECONDS = 10
# backfill 每 3 分鐘一轉，每轉最尾寫一行 done；30 分鐘冇 done = 連續 10 轉行唔完
BACKFILL_LOG = Path(settings.BASE_DIR) / 'data' / 'browser_bulk_backfill.log'
BACKFILL_TAIL_BYTES = 256 * 1024
BACKFILL_MAX_SILENCE_MIN = 30
BACKFILL_FAIL_WINDOW_MIN = 120
BACKFILL_FAIL_MIN_RUNS = 3
BACKFILL_DEDUP_HOURS = 6
# 部機以外嘅備份：成個都冇設定就每星期提一次（唔係故障，係提醒）
EXTERNAL_BACKUP_DEDUP_HOURS = 24
NO_BACKUP_DEDUP_HOURS = 24 * 7
# 還原演習（manage.py restore_drill 寫嘅結果）：係提醒，唔係故障，一星期提一次
DRILL_RECORD = Path(settings.BASE_DIR) / 'data' / restore_drill.RECORD_NAME
DRILL_DEDUP_HOURS = 24 * 7
# 網站 log（planehistory/jsonlog.py 寫嘅 JSON lines）：500 係事件，短 dedup；撞密碼一日提一次
APP_LOG = Path(settings.BASE_DIR) / 'data' / 'django-app.log'
APP_ERROR_DEDUP_HOURS = 1
LOGIN_LOCK_DEDUP_HOURS = 24
GAP_FILL_DEDUP_HOURS = 24
# 接收機歷史鏡像（daily_maintenance 每晚抄一次）：正常最多落後約 24.5 小時，50 = 連續兩晚冇成功
GLOBE_MAX_LAG_HOURS = 50
GLOBE_DEDUP_HOURS = 24
FORECAST_JOB_DEDUP_HOURS = 24
RECEPTION_DEDUP_HOURS = 24
# 接收健康度警報嘅靜音時段（JST 幾點至幾點）：唔係要即刻起身處理嘅事，朝早先講
RECEPTION_QUIET_HOURS = (0, 7)
LOGIN_LOCK_LOGGER = 'web.login_throttle'
JST = timezone(timedelta(hours=9))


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


def _globe_problem(plane_history, now, root=None):
    """接收機歷史鏡像落後太多就回問題描述；`globe_history.enabled` 同 `alert` 都開咗先查。"""
    cfg = globe_sync.mirror_settings(plane_history)
    if not (cfg['enabled'] and cfg['alert']):
        return None
    return globe_history.mirror_problem(globe_history.load_state(root), now, GLOBE_MAX_LAG_HOURS)


def _reception_check_due(now, feed_stale):
    """而家處唔處理接收健康度警報：feed 警報響緊就唔疊加（同一件事），靜音時段留返朝早。"""
    quiet_from, quiet_to = RECEPTION_QUIET_HOURS
    return not feed_stale and not quiet_from <= now.astimezone(JST).hour < quiet_to


def _just_resumed(state, now_t):
    """記低今次行嘅時間；回 True 即係啱啱由停頓返嚟（或者第一次行），仲喺寬限期入面。"""
    last = state.get('last_run_at')
    if last is None or now_t - last > 2 * RUN_INTERVAL_SECONDS + 60:
        state['resumed_at'] = now_t
    state['last_run_at'] = now_t
    return now_t - state.get('resumed_at', now_t) < RESUME_GRACE_SECONDS


def _stats_cache_problem(path, now):
    """統計 cache 有冇問題：唔見咗 / 讀唔到 / 版本唔啱（/api/stats 會回 503）/ 太耐冇更新。"""
    try:
        snapshot = json.loads(Path(path).read_text(encoding='utf-8'))
        generated = datetime.fromisoformat(snapshot['generated_at'])
    except FileNotFoundError:
        return '統計 cache 檔唔見咗，/api/stats 回緊 503 · 行 manage.py refresh_stats_cache'
    except (OSError, ValueError, KeyError, TypeError) as e:
        return f'統計 cache 讀唔到（{type(e).__name__}），/api/stats 回緊 503 · 行 manage.py refresh_stats_cache'
    if snapshot.get('version') != stats_cache.CACHE_VERSION:
        return (f"統計 cache 版本唔啱（檔 v{snapshot.get('version')}，code 要 v{stats_cache.CACHE_VERSION}），"
                '/api/stats 回緊 503 · 行 manage.py refresh_stats_cache')
    age_h = (now - generated).total_seconds() / 3600
    if age_h > STATS_CACHE_MAX_AGE_HOURS:
        return f'統計 cache 已經 {age_h:.0f} 小時冇更新，/stats 顯示緊舊數 · 睇 data/django-stats-cache.err'
    return None


def _disk_problem(free_bytes, min_free_gb, label):
    """剩餘空間少過門檻就回問題描述。free_bytes 係 None（量唔到）當冇事，唔好亂嗌。"""
    if free_bytes is None:
        return None
    free_gb = free_bytes / 1e9
    if free_gb >= min_free_gb:
        return None
    return f'{label}剩返 {free_gb:.1f} GB（少過 {min_free_gb} GB）'


def _mysql_disk_free(cfg, run=subprocess.run):
    """MySQL container 入面資料目錄嘅剩餘空間（bytes）；量唔到回 None。

    MySQL 嘅資料喺 Docker VM 自己嘅磁碟，部機仲有位都可以爆。container 熄咗 / docker 冇回應
    唔喺呢度報：嗰啲 feed alert 會講。
    """
    if not cfg['container']:
        return None
    try:
        r = run([cfg['docker_bin'], 'exec', cfg['container'], 'df', '-Pk', '/var/lib/mysql'],
                capture_output=True, text=True, timeout=DOCKER_PROBE_SECONDS)
        if r.returncode != 0:
            return None
        return int(r.stdout.strip().splitlines()[-1].split()[3]) * 1024
    except (OSError, subprocess.SubprocessError, ValueError, IndexError):
        return None


def _tail_lines(path, max_bytes):
    """讀檔尾最多 max_bytes，回完整嘅行（第一行可能斷開，掉咗佢）。讀唔到回 []。"""
    try:
        with Path(path).open('rb') as f:
            f.seek(0, 2)
            size = f.tell()
            f.seek(max(0, size - max_bytes))
            data = f.read()
    except OSError:
        return []
    lines = data.decode('utf-8', errors='replace').splitlines()
    return lines[1:] if size > max_bytes else lines


def _backfill_problem(lines, now):
    """由 browser_bulk_backfill.log 尾段睇 backfill job 有冇事。lines 係 JSON lines。

    兩種壞法：成個 job 行唔完（冇 done）；行得完但每轉都查詢失敗（有 checked、冇 updated、有 errors）。
    冇嘢要查嗰啲轉（checked 0）唔計。log 啱啱 rotate 完、未有 done 嘅話判斷唔到，當冇事。
    """
    dones = []
    for line in lines:
        try:
            event = json.loads(line)
            if event.get('event') == 'done':
                dones.append((datetime.fromisoformat(event['at']), event))
        except (ValueError, KeyError, TypeError, AttributeError):
            continue
    if not dones:
        return None
    silence_min = (now - dones[-1][0]).total_seconds() / 60
    if silence_min > BACKFILL_MAX_SILENCE_MIN:
        return (f'backfill job 已經 {silence_min:.0f} 分鐘冇一轉行得完（正常每 3 分鐘）'
                '· 睇 data/django-backfill.err')
    since = now - timedelta(minutes=BACKFILL_FAIL_WINDOW_MIN)
    worked = [e for at, e in dones if at >= since and (e.get('checked') or 0) > 0]
    if len(worked) >= BACKFILL_FAIL_MIN_RUNS and all(
            not e.get('updated') and (e.get('errors') or 0) > 0 for e in worked):
        return (f'backfill 最近 {len(worked)} 轉全部查詢失敗（補唔到註冊號 / 機型）'
                '· 睇 data/browser_bulk_backfill.log')
    return None


def _marker_time(path):
    """成功標記檔記低嘅時間（epoch 秒）。

    Prometheus textfile 寫法（`名 <epoch 秒>`）就讀入面個數，否則用檔案修改時間。檔唔存在 raise OSError。
    """
    path = Path(path)
    mtime = path.stat().st_mtime
    try:
        for line in path.read_text(encoding='utf-8', errors='replace').splitlines():
            if line.strip() and not line.startswith('#'):
                value = float(line.split()[-1])
                if 1e9 < value < 1e11:      # 似 epoch 秒先信
                    return value
    except (OSError, ValueError, IndexError):
        pass
    return mtime


def _external_backup_problem(cfg, now_t):
    """部機以外嘅備份太耐冇成功就回問題描述；冇設定 external_marker 回 None。"""
    marker = cfg['external_marker']
    if not marker:
        return None
    name = Path(marker).name
    try:
        age_h = (now_t - _marker_time(marker)) / 3600
    except OSError:
        return f'部機以外嘅備份未成功過：搵唔到成功標記 {name}'
    if age_h > cfg['external_max_age_hours']:
        return f'部機以外嘅備份已經 {age_h:.0f} 小時冇成功（標記 {name}）· 睇備份 script 嘅 log'
    return None


def _no_backup_problem(cfg):
    """兩種備份都冇設定 = 資料得呢部機一份。"""
    if cfg['dir'] or cfg['external_marker']:
        return None
    return '未設定任何備份（backup.dir 同 backup.external_marker 都係空），資料得呢部機一份'


def _restore_drill_problem(cfg, now_t, record_path=None):
    """有備份但未驗過還原得返就回提醒。冇設定備份（嗰樣另外提）或者 drill_max_age_days 係 0 回 None。"""
    if not (cfg['dir'] or cfg['external_marker']) or not cfg['drill_max_age_days']:
        return None
    record = restore_drill.read_record(record_path or DRILL_RECORD)
    try:
        age_days = (now_t - datetime.fromisoformat(record['at']).timestamp()) / 86400
    except (TypeError, KeyError, ValueError):
        return '有備份但未做過還原演習，唔知還原唔還原得返 · 行 manage.py restore_drill'
    if not record.get('ok'):
        return '上次還原演習失敗 · 睇 data/restore-drill.json，修好再行 manage.py restore_drill'
    if age_days > cfg['drill_max_age_days']:
        return f'還原演習已經 {age_days:.0f} 日冇做 · 行 manage.py restore_drill'
    return None


def _read_new(path, offset):
    """由 offset 讀到檔尾，回 (新增嘅行, 新 offset)。同 _scan_worker_timeouts 一樣用 byte offset。

    第一次（offset 係 None）淨係記低而家個位；檔案縮咗（rotate 咗）就由頭再嚟。
    個檔未出現（未出過事）就當 offset 0：第一次出事嗰行都要報。
    """
    try:
        size = Path(path).stat().st_size
    except OSError:
        return [], (0 if offset is None else offset)
    if offset is None:
        return [], size
    if offset > size:
        offset = 0
    try:
        with Path(path).open('r', encoding='utf-8', errors='replace') as f:
            f.seek(offset)
            text = f.read()
            return text.splitlines(), f.tell()
    except OSError:
        return [], offset


def _app_log_findings(lines):
    """網站 log 新增嘅行 → (500 類錯誤 list, 登入鎖定 list)。每項係 parse 咗嘅 dict。"""
    errors, locks = [], []
    for line in lines:
        try:
            entry = json.loads(line)
        except ValueError:
            continue
        if not isinstance(entry, dict):
            continue
        if entry.get('logger') == LOGIN_LOCK_LOGGER:
            locks.append(entry)
        elif entry.get('level') in ('ERROR', 'CRITICAL'):
            errors.append(entry)
    return errors, locks


def _app_error_message(errors):
    last = errors[-1]
    where = ' '.join(str(last[k]) for k in ('method', 'path') if last.get(k)) or last.get('logger', '?')
    reason = (last.get('traceback') or last.get('message') or '').strip().splitlines()
    detail = f' · {reason[-1][:80]}' if reason else ''
    return f'網站出咗 {len(errors)} 個錯誤（最新：{where}{detail}）· 睇 data/django-app.log'


def _login_lock_message(locks):
    ips = sorted({str(e['ip']) for e in locks if e.get('ip')})
    who = f"（{', '.join(ips[:3])}{' 等' if len(ips) > 3 else ''}）" if ips else ''
    return f'有人撞登入密碼：{len(locks)} 次錯太多俾鎖{who}· 睇 data/django-app.log'


class Command(BaseCommand):
    help = 'Push 通知如果 ingest feed 停咗超過 1 小時。'

    def _flag_alert(self, state, key, problem, now_t, dedup_hours, recovered=None):
        """獨立 alert 共用嘅 flag + dedup，做法同 chromium alert 一樣。

        problem 係 None 即係正常，清走 flag（有畀 recovered 就推一次回復通知）。有問題嘅話，
        新事故即刻 push，持續有問題就每 dedup_hours 先再 push 一次。送到（2xx）先記低，
        送唔到下個 cycle（15 分鐘後）重試。state 由 caller 寫返落檔。
        """
        flag, last = f'{key}_alerted', f'{key}_last_alert_at'
        if problem is None:
            if state.pop(flag, None):
                state.pop(last, None)
                self.stdout.write(f'{key} 回復正常')
                if recovered:
                    _send(recovered)
            return
        self.stdout.write(self.style.WARNING(f'{key}: {problem}'))
        if state.get(flag) and (now_t - state.get(last, 0.0)) / 3600 < dedup_hours:
            return
        status = _send(f'ALERT · {problem}')
        if status and 200 <= status < 300:
            state.update({flag: True, last: now_t})
        else:
            self.stdout.write(self.style.ERROR(f'{key} alert push failed (status={status})'))

    def _app_log_alerts(self, state, now_t):
        lines, new_offset = _read_new(APP_LOG, state.get('app_log_offset'))
        errors, locks = _app_log_findings(lines)
        commit = True
        for key, found, message, dedup_hours in (
                ('app_error', errors, _app_error_message, APP_ERROR_DEDUP_HOURS),
                ('login_lock', locks, _login_lock_message, LOGIN_LOCK_DEDUP_HOURS)):
            if not found:
                continue
            self.stdout.write(self.style.WARNING(f'{key} ×{len(found)} 新增'))
            last = f'{key}_last_alert_at'
            if (now_t - state.get(last, 0.0)) / 3600 < dedup_hours:
                continue
            status = _send(f'ALERT · {message(found)}')
            if status and 200 <= status < 300:
                state[last] = now_t
            else:
                commit = False
                self.stdout.write(self.style.ERROR(f'{key} alert push failed (status={status})'))
        if commit and new_offset is not None:
            state['app_log_offset'] = new_offset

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
        backup_cfg = maintenance.backup_settings(settings.PLANE_HISTORY)
        self._flag_alert(state, 'external_backup', _external_backup_problem(backup_cfg, now_t), now_t,
                         EXTERNAL_BACKUP_DEDUP_HOURS)
        self._flag_alert(state, 'no_backup', _no_backup_problem(backup_cfg), now_t, NO_BACKUP_DEDUP_HOURS)
        self._flag_alert(state, 'restore_drill', _restore_drill_problem(backup_cfg, now_t), now_t,
                         DRILL_DEDUP_HOURS)

        # 磁碟空間：部機同 MySQL container 各自計
        try:
            host_free = shutil.disk_usage(Path(settings.BASE_DIR) / 'data').free
        except OSError:
            host_free = None
        mysql_free = _mysql_disk_free(backup_cfg)
        self.stdout.write('disk free: ' + ', '.join(
            f'{label} {"?" if free is None else format(free / 1e9, ".1f")} GB'
            for label, free in (('host', host_free), ('mysql', mysql_free))))
        self._flag_alert(state, 'disk', _disk_problem(host_free, DISK_MIN_FREE_GB, '磁碟'), now_t,
                         DISK_DEDUP_HOURS)
        self._flag_alert(state, 'mysql_disk',
                         _disk_problem(mysql_free, MYSQL_DISK_MIN_FREE_GB, 'MySQL container 磁碟'),
                         now_t, DISK_DEDUP_HOURS)

        # 「太耐冇更新」類：啱啱開機 / 登入 / 瞓醒嗰轉唔查，等其他 job 行完第一次先
        if _just_resumed(state, now_t):
            self.stdout.write('啱啱返嚟，今轉唔查統計 cache / backfill 有冇過期')
        else:
            now_utc = datetime.now(timezone.utc)
            self._flag_alert(state, 'stats_cache', _stats_cache_problem(stats_cache.CACHE_PATH, now_utc),
                             now_t, STATS_CACHE_DEDUP_HOURS)
            self._flag_alert(state, 'backfill',
                             _backfill_problem(_tail_lines(BACKFILL_LOG, BACKFILL_TAIL_BYTES), now_utc),
                             now_t, BACKFILL_DEDUP_HOURS)
            # forecast job 同接收健康度：config `forecast.enabled` 開咗先查，推送再要 `reception_alert`
            reception, forecast_job = forecast_cache.reception_problem(settings.PLANE_HISTORY, now_utc)
            self._flag_alert(state, 'forecast_job', forecast_job, now_t, FORECAST_JOB_DEDUP_HOURS)
            feed_stale = db_err is not None or age_min is None or age_min >= THRESHOLD_MIN
            if _reception_check_due(now_utc, feed_stale):
                self._flag_alert(state, 'reception', reception, now_t, RECEPTION_DEDUP_HOURS,
                                 recovered='✓ 接收健康度警報解除')

        # 網站 log：新嘅 500 同登入鎖定。送唔到就唔推進 offset，下一轉連呢批一齊再試。
        self._app_log_alerts(state, now_t)
        # 補缺口嘅自我檢查（gap_fill.py 每日一次；失敗會每輪再試，連續失敗先報）
        self._flag_alert(state, 'gap_fill', gap_fill.selftest_problem(gap_fill.load_state()), now_t,
                         GAP_FILL_DEDUP_HOURS)
        # raw 存檔 check：落後超過 1 日，獨立 dedup 24 小時
        self._flag_alert(state, 'archive', _archive_check(datetime.now(timezone.utc)), now_t,
                         ARCHIVE_DEDUP_HOURS)
        # 接收機歷史鏡像 check：預設關（globe_history.alert），開咗先查
        self._flag_alert(state, 'globe', _globe_problem(settings.PLANE_HISTORY, datetime.now(timezone.utc)),
                         now_t, GLOBE_DEDUP_HOURS)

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
