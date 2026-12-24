"""每日維護：data/ log rotation 同 MySQL 備份（`manage.py daily_maintenance` 用）。

Log rotation 分兩階段（即係 logrotate 嘅 delaycompress）：
1. 上一次改咗名嘅 `<name>.1` 壓做 `<name>.1.gz`，舊嘅 `.N.gz` 順延一代，最多留 KEEP_GENERATIONS 代。
2. 超過 ROTATE_BYTES 嘅 log 改名做 `<name>.1`。唔即刻壓：launchd 開俾 job 嘅 fd 跟 inode 走，
   改名嗰刻仲行緊嘅 job 會繼續寫入 `.1`，即刻壓會漏咗尾段；等到下一日先壓就冇呢個問題。
   interval job 下次起身，launchd 會喺原路徑開過個新檔。
gunicorn 嘅 access / error log 係 gunicorn 自己開住（唔係 launchd），改名之後要送 SIGUSR1 叫
master 同 worker 重開；搵唔到 web job 嘅 pid 就唔郁呢兩個檔，免得佢繼續寫入一個將會被壓縮嘅檔。
`healthcheck_alert._scan_worker_timeouts()` 本身識處理 django-error.log 變細（offset 重頭計）。

備份：
- `docker exec -e MYSQL_PWD <container> mysqldump …`：MySQL 喺 Docker container 入面，host 冇
  mysqldump。`-e MYSQL_PWD` 冇寫值 = 照抄 docker client 自己嘅環境變數入 container，所以密碼
  唔會出現喺任何 argv（`ps` 睇得到 argv）。MySQL 8 已經將 MYSQL_PWD 標做 deprecated；將來真係
  拎走嘅話 mysqldump 會登入失敗、command 回非 0，備份過期 healthcheck 就會 alert。
- 主 dump 唔包 sightings_raw：MySQL 只留 30 日，長期 raw 靠 data/raw-archive/ 每日存檔，呢度順手抄埋過去。
  另外出一個細嘅 raw tail（`…raw-tail.sql.gz`）：sightings_raw 嘅表結構，加未存檔嗰幾日嘅 row。
  主 dump ＋ raw tail ＋ raw 存檔（`manage.py restore_raw_archive`）先係完整嘅還原，唔使再跑 init_db。
- 三樣（抄 raw 存檔、主 dump、raw tail）各自做：一樣失敗照做其餘，最後先報錯。raw 存檔唔使 DB，
  DB 死咗嗰日照樣抄到。
- 目錄唔存在就當失敗，唔會自動建立：外置碟 / NAS 冇掛嗰陣自動建立，會靜靜雞寫落系統碟。
- 備份有 auth_user 密碼 hash 同 session，全部用 mkstemp（0600 權限）寫，再 os.replace 做正式檔名。
"""

import gzip
import os
import re
import shutil
import signal
import subprocess
import tempfile
import threading
import zlib
from datetime import datetime, timedelta, timezone
from pathlib import Path

from src import raw_archive

ROTATE_BYTES = 50 * 1024 * 1024   # log 超過 50 MB 先 rotate
KEEP_GENERATIONS = 3              # 每個 log 留幾多代 .gz
LOG_SUFFIXES = ('.log', '.err')
# 由 gunicorn 自己開住嘅 log（web plist 嘅 --access-logfile / --error-logfile）
GUNICORN_LOGS = ('django-access.log', 'django-error.log')
WEB_LABEL = 'com.connie.plane-history.web'

DEFAULT_DOCKER_BIN = '/usr/local/bin/docker'
# 部機以外嘅備份（例如另一個 script 每日抄去 NAS）幾耐冇成功就當有事。每日一次嘅話 30 小時
# 即係最少漏咗一次，又容得落遲少少先行。
DEFAULT_EXTERNAL_MAX_AGE_HOURS = 30
DEFAULT_KEEP_BACKUPS = 14
# 還原演習（tracking/services/restore_drill.py）：用邊個 image 開演習 container（同 compose.yaml
# 嘅 server 同一個版本），同埋幾耐冇做就提（一季多少少；0 = 唔提）
DEFAULT_DRILL_IMAGE = 'mysql:8.4'
DEFAULT_DRILL_MAX_AGE_DAYS = 100
RAW_TABLE = 'sightings_raw'
SKIP_TABLES = (RAW_TABLE,)
DUMP_TIMEOUT = 30 * 60            # mysqldump 正常一分鐘內完，卡死就殺
BACKUP_NAME = 'plane_history-%Y%m%dT%H%M%SZ.sql.gz'   # 檔名帶 UTC 開始時間
_BACKUP_RE = re.compile(r'^plane_history-\d{8}T\d{6}Z\.sql\.gz$')
# raw tail 同主 dump 同一個時間戳，還原嗰陣一對一對咁用
TAIL_NAME = 'plane_history-%Y%m%dT%H%M%SZ.raw-tail.sql.gz'
_TAIL_RE = re.compile(r'^(plane_history-\d{8}T\d{6}Z)\.raw-tail\.sql\.gz$')
# 搵「最舊未存檔日」嗰陣向後睇幾多日：MySQL 只留 30 日 raw（src/prune_raw.py 嘅 RETENTION_DAYS），多睇一日
TAIL_LOOKBACK_DAYS = 31
_DUMP_TRAILER = b'-- Dump completed'


class BackupError(RuntimeError):
    """備份失敗：command 要回非 0，launchd 同 healthcheck 先睇得到。"""


# ---------------------------------------------------------------- log rotation

def _is_log(path):
    return path.suffix in LOG_SUFFIXES and not path.name.startswith('.')


def _gzip_file(src, dst):
    """src 壓做 dst：先寫同目錄暫存檔，fsync 之後先 os.replace，壓到一半斷電唔會留低半截 .gz。"""
    fd, tmp = tempfile.mkstemp(dir=dst.parent, prefix=f'.{dst.name}.', suffix='.tmp')
    tmp = Path(tmp)
    try:
        with os.fdopen(fd, 'wb') as raw:
            with gzip.GzipFile(filename=src.name, fileobj=raw, mode='wb', compresslevel=6) as gz, \
                    src.open('rb') as f:
                shutil.copyfileobj(f, gz, 1 << 20)
            raw.flush()
            os.fsync(raw.fileno())
        os.replace(tmp, dst)
        tmp = None
    finally:
        if tmp is not None:
            tmp.unlink(missing_ok=True)


def _shift_generations(base, keep):
    """`<name>.N.gz` 順延一代（最舊嗰代刪走），騰出 `<name>.1.gz`。"""
    base.with_name(f'{base.name}.{keep}.gz').unlink(missing_ok=True)
    for n in range(keep - 1, 0, -1):
        older = base.with_name(f'{base.name}.{n}.gz')
        if older.exists():
            os.replace(older, base.with_name(f'{base.name}.{n + 1}.gz'))


def rotate_logs(data_dir, threshold=ROTATE_BYTES, keep=KEEP_GENERATIONS, web_pid=None):
    """做一次兩階段 rotation，回 {compressed, rotated, skipped, reopened_web[, reopen_error]}。

    web_pid 係 gunicorn master 嘅 pid；None 即係搵唔到，gunicorn 嘅兩個 log 就唔郁。
    """
    data_dir = Path(data_dir)
    keep = max(1, keep)
    result = {'compressed': [], 'rotated': [], 'skipped': [], 'reopened_web': False}

    # 第一階段：上一次改咗名嘅 .1（基本上已經冇人寫）壓縮
    for pending in sorted(data_dir.glob('*.1')):
        base = pending.with_suffix('')
        if not pending.is_file() or not _is_log(base):
            continue
        _shift_generations(base, keep)
        _gzip_file(pending, base.with_name(f'{base.name}.1.gz'))
        pending.unlink()
        result['compressed'].append(base.name)

    # 第二階段：超過門檻嘅 log 改名做 .1，留返下一次先壓
    reopen = False
    for log in sorted(p for p in data_dir.iterdir() if p.is_file() and _is_log(p)):
        if log.stat().st_size <= threshold:
            continue
        if log.name in GUNICORN_LOGS and web_pid is None:
            result['skipped'].append(log.name)
            continue
        os.replace(log, log.with_name(f'{log.name}.1'))
        result['rotated'].append(log.name)
        reopen = reopen or log.name in GUNICORN_LOGS

    if reopen:
        try:
            os.kill(web_pid, signal.SIGUSR1)
            result['reopened_web'] = True
        except OSError as e:
            # web 啱啱死咗：launchd KeepAlive 重開嗰陣會喺原路徑開新檔，唔使理
            result['reopen_error'] = str(e)
    return result


def web_master_pid():
    """web job（gunicorn master）嘅 pid；攞唔到，或者個 process 唔係 gunicorn，就回 None。"""
    try:
        listing = subprocess.check_output(['launchctl', 'list'], text=True, timeout=10)
    except (OSError, subprocess.SubprocessError):
        return None
    pid = None
    for line in listing.splitlines()[1:]:
        parts = line.split('\t')
        if len(parts) >= 3 and parts[2] == WEB_LABEL and parts[0].isdigit():
            pid = int(parts[0])
            break
    if pid is None:
        return None
    try:
        command = subprocess.check_output(['ps', '-o', 'command=', '-p', str(pid)],
                                          text=True, timeout=10)
    except (OSError, subprocess.SubprocessError):
        return None
    return pid if 'gunicorn' in command else None


# ---------------------------------------------------------------- 備份

def backup_settings(plane_history):
    """由 settings.PLANE_HISTORY 攞 backup block，補返預設值。dir 空 = 未啟用。

    `external_marker`：呢個 project 以外嘅備份（例如另一個 script 抄去 NAS）每次成功都會重寫
    嘅檔。有設定嘅話 healthcheck_alert 會睇佢幾耐冇更新，呢度唔會寫佢。
    """
    cfg = plane_history.get('backup') or {}
    drill_days = cfg.get('drill_max_age_days')
    return {
        'dir': str(cfg.get('dir') or '').strip(),
        'container': str(cfg.get('container') or '').strip(),
        'docker_bin': cfg.get('docker_bin') or DEFAULT_DOCKER_BIN,
        'keep': max(1, int(cfg.get('keep') or DEFAULT_KEEP_BACKUPS)),
        'external_marker': str(cfg.get('external_marker') or '').strip(),
        'external_max_age_hours': float(cfg.get('external_max_age_hours') or DEFAULT_EXTERNAL_MAX_AGE_HOURS),
        'drill_image': str(cfg.get('drill_image') or DEFAULT_DRILL_IMAGE).strip(),
        # 0 係有意思嘅值（唔提），所以唔可以用 `or`
        'drill_max_age_days': max(0.0, float(DEFAULT_DRILL_MAX_AGE_DAYS if drill_days is None else drill_days)),
    }


def backup_files(target):
    """備份目錄入面嘅備份檔，舊到新（檔名帶 UTC 時間，字母序就係時間序）。"""
    return sorted(p for p in Path(target).iterdir() if p.is_file() and _BACKUP_RE.match(p.name))


def tail_for(dump):
    """主 dump 嗰份 raw tail 嘅路徑（同一個時間戳，檔名格式睇 TAIL_NAME）；個檔未必存在。"""
    dump = Path(dump)
    return dump.with_name(dump.name[:-len('.sql.gz')] + '.raw-tail.sql.gz')


def backup_time(name):
    """由備份檔名攞返備份開始時間（UTC）；唔使 stat 個檔，網絡碟慢都唔受影響。"""
    return datetime.strptime(name, BACKUP_NAME).replace(tzinfo=timezone.utc)


def dump_command(docker_bin, container, user, database):
    """mysqldump 嘅 argv。冇密碼：`-e MYSQL_PWD` 由 docker client 嘅環境變數帶入 container。"""
    return [docker_bin, 'exec', '-e', 'MYSQL_PWD', container,
            'mysqldump', '-u', user, '--single-transaction', '--no-tablespaces',
            *[f'--ignore-table={database}.{table}' for table in SKIP_TABLES],
            database]


def tail_floor(archived, now):
    """raw tail 由邊個時間開始：最近 TAIL_LOOKBACK_DAYS 日入面最舊嗰個未存檔 UTC 日嘅 00:00。

    今日一定未存檔，所以最遲係今日 00:00；存檔中間穿咗窿（例如等緊補缺口）就由個窿開始。
    回 `seen_at` 比較用嘅字串（帶 6 位微秒，原因睇 raw_archive.iso_bound）。
    """
    today = now.astimezone(timezone.utc).date()
    day = today - timedelta(days=TAIL_LOOKBACK_DAYS)
    while day < today and day in archived:
        day += timedelta(days=1)
    return raw_archive.iso_bound(raw_archive.day_start(day))


def tail_command(docker_bin, container, user, database, floor):
    """raw tail 嘅 argv：sightings_raw 嘅表結構，加 `seen_at >= floor` 嘅 row。

    docker exec 唔經 shell，`--where=…` 成個係一個 argument；floor 係 code 自己砌嘅時間字串。
    """
    return [docker_bin, 'exec', '-e', 'MYSQL_PWD', container,
            'mysqldump', '-u', user, '--single-transaction', '--no-tablespaces',
            f"--where=seen_at >= '{floor}'", database, RAW_TABLE]


def _verify_gzip(path):
    """由頭讀到尾驗 gzip CRC，回解壓後大細。"""
    total = 0
    try:
        with gzip.open(path, 'rb') as f:
            for chunk in iter(lambda: f.read(1 << 20), b''):
                total += len(chunk)
    except (OSError, EOFError, zlib.error) as e:
        raise BackupError(f'備份檔讀返出錯：{e}') from e
    return total


def _write_dump(cmd, env, final, secret, popen, timeout):
    """跑 mysqldump，串流 gzip 落同目錄暫存檔；驗完先 os.replace 做 final。回 (壓縮後, 解壓後) 大細。"""
    fd, tmp = tempfile.mkstemp(dir=final.parent, prefix=f'.{final.name}.', suffix='.tmp')
    tmp = Path(tmp)
    tail = b''
    try:
        with os.fdopen(fd, 'wb') as raw, tempfile.TemporaryFile() as errf:
            with gzip.GzipFile(filename=final.name[:-3], fileobj=raw, mode='wb',
                               compresslevel=6) as gz:
                proc = popen(cmd, env=env, stdout=subprocess.PIPE, stderr=errf)
                watchdog = threading.Timer(timeout, proc.kill)
                watchdog.start()
                try:
                    for chunk in iter(lambda: proc.stdout.read(1 << 20), b''):
                        gz.write(chunk)
                        tail = (tail + chunk)[-512:]
                    rc = proc.wait()
                finally:
                    watchdog.cancel()
                    proc.stdout.close()
            raw.flush()
            os.fsync(raw.fileno())
            errf.seek(0)
            err = errf.read(2000).decode('utf-8', 'replace').strip()
        if secret:
            err = err.replace(secret, '<password>')
        if rc != 0:
            raise BackupError(f'mysqldump 失敗（rc={rc}）：{err[:300]}')
        if _DUMP_TRAILER not in tail:
            raise BackupError('mysqldump 輸出唔完整（尾段冇 Dump completed）')
        plain = _verify_gzip(tmp)
        os.replace(tmp, final)
        tmp = None
        return final.stat().st_size, plain
    finally:
        if tmp is not None:
            tmp.unlink(missing_ok=True)


def prune_backups(target, keep):
    """只留最新 keep 份 dump 同佢哋嘅 raw tail；淨係刪符合備份檔名格式嘅檔，目錄入面其他嘢唔掂。

    冇咗主 dump 嘅 raw tail（主 dump 啱啱刪咗，或者俾人手刪咗）一齊刪：得 tail 冇 dump 還原唔到。
    """
    files = backup_files(target)
    old = files[:-keep] if len(files) > keep else []
    for p in old:
        p.unlink()
    removed = [p.name for p in old]
    kept = {p.name[:-len('.sql.gz')] for p in files[len(old):]}
    for p in sorted(Path(target).iterdir()):
        m = _TAIL_RE.match(p.name)
        if m and p.is_file() and m.group(1) not in kept:
            p.unlink()
            removed.append(p.name)
    return removed


def sync_raw_archive(src_dir, dst_dir):
    """data/raw-archive/ 嘅日檔抄去備份目錄。已有（大細一樣）就跳過；備份度嘅舊檔永遠唔刪。"""
    src_dir, dst_dir = Path(src_dir), Path(dst_dir)
    if not src_dir.is_dir():
        return []
    dst_dir.mkdir(exist_ok=True)   # 唔加 parents：備份目錄本身唔見咗就要 fail
    copied = []
    for src in sorted(src_dir.glob('sightings-*.jsonl.gz')):
        dst = dst_dir / src.name
        if dst.exists() and dst.stat().st_size == src.stat().st_size:
            continue
        fd, tmp = tempfile.mkstemp(dir=dst_dir, prefix=f'.{src.name}.', suffix='.tmp')
        os.close(fd)
        try:
            shutil.copyfile(src, tmp)
            os.replace(tmp, dst)
        except BaseException:
            Path(tmp).unlink(missing_ok=True)
            raise
        copied.append(src.name)
    return copied


def run_backup(plane_history, now=None, popen=subprocess.Popen, raw_archive_dir=None,
               timeout=DUMP_TIMEOUT):
    """做一次備份。backup.dir 未設定回 {'skipped': …}。

    抄 raw 存檔、主 dump、raw tail 各自做：一樣失敗照做其餘，最後先 raise BackupError
    （`.result` 係做成咗嘅部分）。raw tail 要有主 dump 先做，得 tail 冇 dump 還原唔到。
    """
    cfg = backup_settings(plane_history)
    if not cfg['dir']:
        return {'skipped': 'backup.dir 未設定'}
    target = Path(cfg['dir'])
    if not target.is_dir():
        raise BackupError(f'備份目錄唔存在：{target}（外置碟 / NAS 冇掛？）')
    if raw_archive_dir is None:
        raw_archive_dir = raw_archive.ARCHIVE_DIR
    now = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    result, problems = {}, []

    # raw 存檔唔使 DB，最先做：DB 或者 docker 死咗嗰日照樣抄到
    try:
        result['raw_archive_copied'] = len(sync_raw_archive(raw_archive_dir, target / 'raw-archive'))
    except OSError as e:
        problems.append(f'抄 raw 存檔失敗：{e}')

    if not cfg['container']:
        problems.append('backup.container 未設定')
    else:
        mysql = plane_history['mysql']
        env = {**os.environ, 'MYSQL_PWD': mysql['password']}
        where = (cfg['docker_bin'], cfg['container'], mysql['user'], mysql['database'])
        final = target / now.strftime(BACKUP_NAME)
        try:
            size, plain = _write_dump(dump_command(*where), env, final, mysql['password'], popen, timeout)
        except (BackupError, OSError) as e:
            problems.append(f'DB dump 失敗：{e}')
        else:
            result.update(file=final.name, bytes=size, sql_bytes=plain)
            floor = tail_floor(raw_archive.archived_days(raw_archive_dir), now)
            tail = tail_for(final)
            try:
                size, _ = _write_dump(tail_command(*where, floor), env, tail, mysql['password'],
                                      popen, timeout)
                result.update(raw_tail=tail.name, raw_tail_bytes=size, raw_tail_from=floor)
            except (BackupError, OSError) as e:
                problems.append(f'raw tail 失敗：{e}')
            result['removed'] = prune_backups(target, cfg['keep'])

    if problems:
        error = BackupError('；'.join(problems))
        error.result = result
        raise error
    return result
