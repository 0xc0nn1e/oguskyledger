"""還原演習：將備份還原入一個用完即棄嘅 MySQL container，驗完即刪（`manage.py restore_drill`）。

備份有冇用，要還原過先知。做法：
1. 攞備份：指定嘅檔（呢個 project 嘅主 dump，可以連 raw tail；或者其他 mysqldump 出嘅成個 DB）。
   冇指定就用 `backup.dir` 入面最新嗰份（連佢嘅 raw tail）；`backup.dir` 冇設定或者未有備份，就即場由
   現有 DB dump 一份落暫存目錄（同每日備份一模一樣嘅指令），做完即刪。即場 dump 驗到還原流程同
   dump 格式，但驗唔到放喺第二度（例如 NAS）嗰份備份：嗰啲要攞一份落嚟，用 `--dump` 指定。
2. 開一個新嘅 MySQL container：名係 `plane-history-restore-drill-<隨機>`，只聽 127.0.0.1 一個隨機
   port，限咗記憶體同 CPU；root 密碼係隨機嘅，淨係經環境變數傳，唔入 argv。將備份灌入去。
3. 驗：表齊唔齊（同現有 DB 比）、主要嘅表有冇 row、最新嘅 pass 幾時、raw 存檔最新嗰幾日讀唔讀得返
   入去（喺演習 DB 入面刪走嗰日再由存檔寫返，行數要同備份對得上）。
4. 刪走 container（連 volume），結果寫入 `data/restore-drill.json`，healthcheck_alert 靠佢提你幾時再做。
   未開 container 就停咗嗰啲（搵唔到備份檔、有其他演習 container、即場 dump 失敗）唔算做過，唔改上次嘅結果。

**唔會掂現有嘅 DB**：所有會改嘢嘅指令都只係對住自己開嗰個 container（名一定係 PREFIX 開頭、開之前
確認冇其他演習 container）；現有 DB 只會讀（表清單，同埋即場 dump 嗰陣做一次 mysqldump）。
"""

import contextlib
import gzip
import json
import os
import secrets
import subprocess
import tempfile
import threading
import time
import zlib
from datetime import datetime, timezone
from pathlib import Path

from src import raw_archive
from tracking.services import maintenance, raw_restore

PREFIX = 'plane-history-restore-drill-'
DATABASE = 'plane_history'
# 同 compose.yaml 嘅 server 設定一樣：seen_at 等字串欄嘅比較靠 utf8mb4_unicode_ci
SERVER_ARGS = ('--character-set-server=utf8mb4', '--collation-server=utf8mb4_unicode_ci', '--skip-log-bin')
MEMORY = '768m'   # 同現有嘅 container 共用一個 Docker VM，唔好搶晒
CPUS = '1'
READY_TIMEOUT = 180
LOAD_TIMEOUT = 30 * 60
KEY_TABLES = ('aircraft_passes', 'aircraft_registry_cache')
RAW_DAYS = 2                # 驗 raw 存檔最新嗰幾多日
MAX_PASS_LAG_HOURS = 48     # 備份入面最新嘅 pass 比備份時間舊過咁多 = 備份嗰陣資料已經停咗
RECORD_NAME = 'restore-drill.json'
FRESH_NOTE = ('即場 dump：驗到還原流程同 dump 格式，驗唔到放喺第二度（例如 NAS）嗰份備份；'
              '想驗嗰份就攞一個檔落嚟，用 --dump 指定')


class DrillError(RuntimeError):
    """演習做唔落去（開唔到 container、灌唔入、備份檔壞）。"""


def _docker(run, docker_bin, args, env=None, timeout=60, check=True):
    try:
        proc = run([docker_bin, *args], env=env, capture_output=True, text=True, timeout=timeout)
    except (OSError, subprocess.SubprocessError) as e:
        raise DrillError(f'docker {args[0]} 行唔到：{e}') from e
    if check and proc.returncode != 0:
        raise DrillError(f'docker {args[0]} 失敗（rc={proc.returncode}）：{(proc.stderr or "").strip()[:300]}')
    return proc


def check_free(docker_bin, name, run=subprocess.run):
    """確認個名係演習專用、而且冇其他演習 container：之後先敢對住呢個名開同刪。

    有其他演習 container，即係有另一個演習行緊，或者上次演習中途俾人殺咗留低咗。兩樣都唔會自動刪
    （唔係今次開嘅嘢唔掂）：停低，叫你自己睇。
    """
    if not name.startswith(PREFIX):
        raise DrillError(f'container 名要係 {PREFIX} 開頭：{name}')
    others = _docker(run, docker_bin, ['ps', '-a', '--filter', f'name=^{PREFIX}',
                                       '--format', '{{.Names}}']).stdout.split()
    if others:
        raise DrillError(f'已經有演習 container：{"、".join(others)}。'
                         '冇第二個演習行緊嘅話係上次留低嘅，用 docker rm -f -v <名> 刪走先')


def start(docker_bin, name, password, image, run=subprocess.run):
    """開演習用嘅 container。`--pull never`：唔會靜靜雞下載 image，本機冇就報錯。"""
    if not name.startswith(PREFIX):
        raise DrillError(f'container 名要係 {PREFIX} 開頭：{name}')
    _docker(run, docker_bin, [
        'run', '-d', '--rm', '--pull', 'never', '--name', name, '--memory', MEMORY, '--cpus', CPUS,
        '-e', 'MYSQL_ROOT_PASSWORD', '-e', f'MYSQL_DATABASE={DATABASE}', '-p', '127.0.0.1::3306',
        image, *SERVER_ARGS,
    ], env={**os.environ, 'MYSQL_ROOT_PASSWORD': password}, timeout=120)


def wait_ready(docker_bin, name, run=subprocess.run, sleep=time.sleep, timeout=None):
    """等 MySQL 起好。行 TCP：初始化期間嘅臨時 server 只聽 socket，所以初始化完先會通。"""
    timeout = READY_TIMEOUT if timeout is None else timeout
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        proc = _docker(run, docker_bin, ['exec', name, 'mysqladmin', 'ping', '-h', '127.0.0.1', '--silent'],
                       timeout=30, check=False)
        if proc.returncode == 0:
            return
        if 'No such container' in (proc.stderr or ''):
            raise DrillError('演習 container 一開就死咗（記憶體唔夠？）')
        sleep(2)
    raise DrillError(f'演習 container 入面嘅 MySQL {timeout} 秒都未起好')


def host_port(docker_bin, name, run=subprocess.run):
    """container 嘅 3306 開咗喺本機邊個 port。"""
    for line in _docker(run, docker_bin, ['port', name, '3306/tcp']).stdout.splitlines():
        host, _, port = line.strip().rpartition(':')
        if host == '127.0.0.1' and port.isdigit():
            return int(port)
    raise DrillError('攞唔到演習 container 嘅 port')


def load(docker_bin, name, password, path, popen=subprocess.Popen, timeout=None):
    """將一個 `.sql.gz` 灌入演習 container，回解壓後嘅 bytes。"""
    if not name.startswith(PREFIX):
        raise DrillError(f'container 名要係 {PREFIX} 開頭：{name}')
    timeout = LOAD_TIMEOUT if timeout is None else timeout
    path = Path(path)
    cmd = [docker_bin, 'exec', '-i', '-e', 'MYSQL_PWD', name,
           'mysql', '-uroot', '--default-character-set=utf8mb4', DATABASE]
    total, broken = 0, None
    with tempfile.TemporaryFile() as errf:
        try:
            proc = popen(cmd, env={**os.environ, 'MYSQL_PWD': password},
                         stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=errf)
        except OSError as e:
            raise DrillError(f'docker exec 行唔到：{e}') from e
        watchdog = threading.Timer(timeout, proc.kill)
        watchdog.start()
        try:
            try:
                with gzip.open(path, 'rb') as f:
                    for chunk in iter(lambda: f.read(1 << 20), b''):
                        proc.stdin.write(chunk)
                        total += len(chunk)
            except BrokenPipeError:
                pass   # mysql 自己收咗工：等 rc 同 stderr 講原因
            except (OSError, EOFError, zlib.error) as e:
                broken = e
                proc.kill()
            finally:
                with contextlib.suppress(OSError):
                    proc.stdin.close()
            rc = proc.wait()
        finally:
            watchdog.cancel()
        errf.seek(0)
        err = errf.read(2000).decode('utf-8', 'replace').strip().replace(password, '<password>')
    if broken is not None:
        raise DrillError(f'備份檔 {path.name} 讀唔到：{broken}')
    if rc != 0:
        died = rc == 137 or 'is not running' in err or 'No such container' in err
        hint = f'（演習 container 死咗：記憶體上限 {MEMORY} 唔夠？）' if died else ''
        raise DrillError(f'灌入 {path.name} 失敗（rc={rc}）{hint}：{err[:300]}')
    return total


def remove(docker_bin, name, run=subprocess.run):
    """刪走演習 container 同佢嘅 volume。淨係刪 PREFIX 開頭嘅名；刪唔到都唔 raise。"""
    if not name.startswith(PREFIX):
        return
    with contextlib.suppress(OSError, subprocess.SubprocessError):
        run([docker_bin, 'rm', '-f', '-v', name], capture_output=True, text=True, timeout=120)


def _connect(port, password):
    import pymysql  # 擺入嚟：test 用假 connection，唔使有 driver

    return pymysql.connect(host='127.0.0.1', port=port, user='root', password=password,
                           database=DATABASE, charset='utf8mb4',
                           connect_timeout=10, read_timeout=600, write_timeout=600)


def _check_raw_day(conn, cursor, day, archive_dir):
    """喺演習 DB 入面由存檔重寫一日：刪走備份帶入嚟嗰日嘅 row，再由存檔寫返，行數要對得上。"""
    before = raw_restore.count_rows(cursor, day)
    try:
        if before:
            lo, hi = raw_archive.day_bounds(day)
            cursor.execute('DELETE FROM sightings_raw WHERE seen_at >= %s AND seen_at < %s', (lo, hi))
        rows = raw_restore.restore_day(cursor, day, archive_dir=archive_dir)
        conn.commit()
    except Exception as e:   # RestoreError（存檔壞咗），或者 DB driver 嘅 exception（例如 id 撞咗）
        conn.rollback()
        problem = str(e) if isinstance(e, raw_restore.RestoreError) else (
            f'{day} 嘅 raw 存檔寫唔返入去：{e}（存檔同備份唔係出自同一個 DB？）')
        return {'day': day.isoformat(), 'error': problem}, problem
    item = {'day': day.isoformat(), 'archive_rows': rows}
    problem = None
    if before:
        item['dump_rows'] = before
        if rows < before:
            problem = f'{day} 嘅 raw 存檔得 {rows} 行，備份入面有 {before} 行（存檔少咗）'
    return item, problem


def verify(conn, live_tables, dumped_at, raw_days=RAW_DAYS, archive_dir=None):
    """驗還原出嚟嘅 DB，回 (facts, problems)。conn 一定要係演習 container 嘅 connection：會寫入。"""
    cursor = conn.cursor()
    cursor.execute('SHOW TABLES')
    restored = {row[0] for row in cursor.fetchall()}
    facts = {'tables': len(restored)}
    problems = []
    missing = sorted(set(live_tables) - restored - {maintenance.RAW_TABLE})
    if missing:
        problems.append('還原之後冇咗呢啲表：' + '、'.join(missing))
    for table in KEY_TABLES:
        if table in restored:
            cursor.execute(f'SELECT COUNT(*) FROM {table}')
            facts[table] = cursor.fetchone()[0]
            if not facts[table]:
                problems.append(f'{table} 還原之後係空嘅')
    if facts.get('aircraft_passes'):
        cursor.execute('SELECT MAX(last_seen) FROM aircraft_passes')
        newest = cursor.fetchone()[0]
        lag = (dumped_at - datetime.fromisoformat(newest)).total_seconds() / 3600
        facts.update(newest_pass=newest, newest_pass_lag_hours=round(lag, 1))
        if lag > MAX_PASS_LAG_HOURS:
            problems.append(f'備份入面最新嘅 pass 比備份時間舊 {lag:.0f} 小時')
    if maintenance.RAW_TABLE not in restored:
        problems.append(f'冇 {maintenance.RAW_TABLE} 表：主 dump 唔包佢，要連 raw tail 一齊還原')
    elif raw_days:
        facts['raw_archive'] = []
        for day in sorted(raw_archive.archived_days(archive_dir))[-raw_days:]:
            item, problem = _check_raw_day(conn, cursor, day, archive_dir)
            facts['raw_archive'].append(item)
            if problem:
                problems.append(problem)
    return facts, problems


def _fresh_dump(plane_history, cfg, folder, now, popen, archive_dir):
    """即場由現有 DB dump 一份（主 dump ＋ raw tail）落 folder，指令同每日備份一樣。"""
    if not cfg['container']:
        raise DrillError('backup.container 未設定：冇得即場 dump，要用 --dump 指定備份檔')
    mysql = plane_history['mysql']
    env = {**os.environ, 'MYSQL_PWD': mysql['password']}
    where = (cfg['docker_bin'], cfg['container'], mysql['user'], mysql['database'])
    dump = folder / now.strftime(maintenance.BACKUP_NAME)
    tail = folder / now.strftime(maintenance.TAIL_NAME)
    floor = maintenance.tail_floor(raw_archive.archived_days(archive_dir), now)
    try:
        maintenance._write_dump(maintenance.dump_command(*where), env, dump, mysql['password'],
                                popen, maintenance.DUMP_TIMEOUT)
        maintenance._write_dump(maintenance.tail_command(*where, floor), env, tail, mysql['password'],
                                popen, maintenance.DUMP_TIMEOUT)
    except (maintenance.BackupError, OSError) as e:
        raise DrillError(f'即場 dump 失敗：{e}') from e
    return dump, tail


def _latest_backup(cfg):
    """`backup.dir` 入面最新嗰份主 dump 同佢嘅 raw tail（冇 tail 就 None）；冇備份回 None。"""
    if not cfg['dir']:
        return None
    try:
        files = maintenance.backup_files(cfg['dir'])
    except OSError as e:
        raise DrillError(f'讀唔到備份目錄：{e}') from e
    if not files:
        return None
    tail = maintenance.tail_for(files[-1])
    return files[-1], tail if tail.is_file() else None


def _dump_time(path):
    """備份係幾時做嘅：呢個 project 嘅檔名有 UTC 時間，其他檔用修改時間。"""
    try:
        return maintenance.backup_time(path.name)
    except ValueError:
        return datetime.fromtimestamp(path.stat().st_mtime, timezone.utc)


def write_record(path, record):
    """結果寫入 path：先寫暫存檔再 os.replace。淨係記檔名，唔記路徑。"""
    path = Path(path)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f'.{path.name}.', suffix='.tmp')
    try:
        with os.fdopen(fd, 'w', encoding='utf-8') as f:
            json.dump(record, f, ensure_ascii=False, indent=1)
            f.write('\n')
        os.chmod(tmp, 0o644)
        os.replace(tmp, path)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise


def read_record(path):
    """上次演習嘅結果；未做過或者個檔壞咗回 None。"""
    try:
        record = json.loads(Path(path).read_text(encoding='utf-8'))
    except (OSError, ValueError):
        return None
    return record if isinstance(record, dict) else None


def run_drill(plane_history, live_tables, record_path, dump=None, tail=None, raw_days=RAW_DAYS,
              now=None, archive_dir=None, run=subprocess.run, popen=subprocess.Popen,
              connect=_connect, sleep=time.sleep):
    """做一次演習，回結果（`ok`、`problems` 等），同一份嘢寫入 record_path。唔會 raise DrillError。

    未去到開 container 就停咗（結果有 `not_run`）唔寫 record_path：上次真係做過嗰次嘅結果照留。
    """
    cfg = maintenance.backup_settings(plane_history)
    docker_bin = cfg['docker_bin']
    now = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    started = time.monotonic()
    name = PREFIX + secrets.token_hex(4)
    password = secrets.token_hex(16)
    record = {'at': now.isoformat(timespec='seconds'), 'ok': False}
    attempted = False
    try:
        with contextlib.ExitStack() as stack:
            latest = _latest_backup(cfg) if dump is None else None
            if dump is not None:
                dump, tail = Path(dump), Path(tail) if tail else None
                for path in filter(None, (dump, tail)):
                    if not path.is_file():
                        raise DrillError(f'搵唔到備份檔：{path.name}')
                record['source'] = 'file'
            elif latest:
                dump, tail = latest
                record['source'] = 'backup_dir'
            else:
                folder = Path(stack.enter_context(tempfile.TemporaryDirectory(prefix='plane-history-drill-')))
                dump, tail = _fresh_dump(plane_history, cfg, folder, now, popen, archive_dir)
                record['source'] = 'fresh'
                record['note'] = FRESH_NOTE
            record['dump'] = dump.name
            if tail:
                record['raw_tail'] = tail.name
            dumped_at = _dump_time(dump)
            check_free(docker_bin, name, run)
            # 開之前就登記好要刪：docker run 就算超時，開咗一半嘅 container 都會清走
            stack.callback(remove, docker_bin, name, run)
            attempted = True
            start(docker_bin, name, password, cfg['drill_image'], run)
            wait_ready(docker_bin, name, run, sleep)
            port = host_port(docker_bin, name, run)
            record['sql_bytes'] = load(docker_bin, name, password, dump, popen)
            if tail:
                record['sql_bytes'] += load(docker_bin, name, password, tail, popen)
            try:
                conn = connect(port, password)
                try:
                    facts, problems = verify(conn, live_tables, dumped_at, raw_days, archive_dir)
                finally:
                    conn.close()
            except DrillError:
                raise
            except Exception as e:   # DB driver 嘅 exception（連唔到、SQL 出錯）：當演習失敗，照樣記低
                raise DrillError(f'驗證還原出嚟嘅 DB 嗰陣出錯：{e}') from e
        record.update(facts)
        record['problems'] = problems
        record['ok'] = not problems
    except DrillError as e:
        record['problems'] = [str(e)]
    record['seconds'] = round(time.monotonic() - started, 1)
    if attempted:
        write_record(record_path, record)
    else:
        record['not_run'] = True
    return record
