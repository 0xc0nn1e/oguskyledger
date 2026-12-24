"""還原工具嘅 test：raw 存檔讀返入 DB（raw_restore）、還原演習（restore_drill）、演習提醒。

全部 SimpleTestCase：DB 用記憶體入面嘅假表，docker 用假嘅 run / popen，唔會開 container。
"""

import contextlib
import gzip
import json
import subprocess
import tempfile
from datetime import date, datetime, timedelta, timezone
from io import BytesIO, StringIO
from pathlib import Path
from unittest import mock

from django.core.management import call_command
from django.core.management.base import CommandError
from django.db import IntegrityError
from django.test import SimpleTestCase

from src import raw_archive
from tracking.management.commands import healthcheck_alert
from tracking.management.commands import restore_raw_archive as restore_command
from tracking.services import maintenance, raw_restore, restore_drill

DAY = date(2026, 12, 10)
NOW = datetime(2026, 12, 12, 4, 30, tzinfo=timezone.utc)


def raw_row(row_id, seen_at, icao='abc123', raw=None):
    """一行 raw（次序同 raw_archive.COLUMNS），raw_json 係 DB 入面嗰種字串。"""
    raw = json.dumps({'hex': icao, 'n': row_id}) if raw is None else raw
    return (row_id, seen_at, 'rx', 'src', icao, 'TST123 ', 'A3', 38000.0, 38100.0, 450.5, 271.0, 1.5, 2.5, raw)


def day_rows(day, count, first_id=1):
    return [raw_row(first_id + n, f'{day.isoformat()}T{n % 24:02d}:00:0{n % 10}.000001+00:00')
            for n in range(count)]


def write_archive(folder, day, rows):
    return raw_archive.write_day_file(day, rows, archive_dir=folder)


class FakeRawDB:
    """記憶體入面嘅 sightings_raw：識答 raw_restore 同 restore_drill.verify 用嘅 query。

    connection 同 cursor 係同一個 object。id 係 primary key：重複就 raise IntegrityError。
    """

    def __init__(self, rows=(), tables=None, counts=None, newest_pass=None):
        self.rows = [dict(zip(raw_archive.COLUMNS, row)) for row in rows]
        self.saved = list(self.rows)
        self.tables = tables
        self.counts = counts or {}
        self.newest_pass = newest_pass
        self.statements = []
        self.batches = []
        self.next_id = 100000
        self.result = None
        self.closed = False

    def cursor(self):
        return self

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def _in_range(self, row, lo, hi):
        return lo <= row['seen_at'] < hi

    def execute(self, sql, params=None):
        self.statements.append(sql)
        if sql == 'SHOW TABLES':
            self.result = [(name,) for name in self.tables]
        elif sql.startswith('SELECT COUNT(*) FROM sightings_raw WHERE'):
            self.result = [(sum(self._in_range(row, *params) for row in self.rows),)]
        elif sql.startswith('SELECT COUNT(*) FROM '):
            self.result = [(self.counts[sql.rsplit(' ', 1)[1]],)]
        elif sql.startswith('SELECT MAX(last_seen)'):
            self.result = [(self.newest_pass,)]
        elif sql.startswith('DELETE FROM sightings_raw WHERE'):
            self.rows = [row for row in self.rows if not self._in_range(row, *params)]
        else:
            raise AssertionError(f'冇預計到嘅 SQL：{sql}')

    def executemany(self, sql, batch):
        self.statements.append(sql)
        self.batches.append(len(batch))
        columns = [c.strip() for c in sql[sql.index('(') + 1:sql.index(')')].split(',')]
        for values in batch:
            row = dict(zip(columns, values))
            if 'id' not in row:
                self.next_id += 1
                row['id'] = self.next_id
            if any(row['id'] == other['id'] for other in self.rows):
                raise IntegrityError(1062, f"Duplicate entry '{row['id']}' for key 'PRIMARY'")
            self.rows.append(row)

    def fetchone(self):
        return self.result[0]

    def fetchall(self):
        return self.result

    def commit(self):
        self.saved = list(self.rows)

    def rollback(self):
        self.rows = list(self.saved)

    def close(self):
        self.closed = True


class RawRestoreTests(SimpleTestCase):
    """`raw_restore`：存檔讀返做 DB 嘅 row、邊啲日子會寫、寫完要對數。"""

    def test_讀返出嚟同寫入去嗰陣一樣(self):
        rows = [raw_row(7, '2026-12-10T00:00:00.348311+00:00', raw='{"hex": "abc123", "flight": "中文 "}'),
                raw_row(8, '2026-12-10T23:59:59.999999+00:00', raw='唔係 JSON')]
        with tempfile.TemporaryDirectory() as d:
            write_archive(d, DAY, rows)
            back = list(raw_restore.read_day(DAY, d))
        self.assertEqual(len(back), 2)
        self.assertEqual(back[0][:13], rows[0][:13])
        # raw_json 喺存檔係 object：寫返做 compact JSON 字串，中文唔 escape
        self.assertEqual(back[0][13], '{"hex":"abc123","flight":"中文 "}')
        self.assertEqual(json.loads(back[0][13]), json.loads(rows[0][13]))
        # parse 唔到嘅 raw_json 存檔照原字串留低，讀返都係原字串
        self.assertEqual(back[1], rows[1])

    def test_唔屬於嗰日嘅行_壞_JSON_斷咗嘅檔都唔收(self):
        with tempfile.TemporaryDirectory() as d:
            d = Path(d)
            write_archive(d, DAY, [raw_row(1, '2026-12-10T05:00:00.000001+00:00'),
                                   raw_row(2, '2026-12-11T00:00:00.000001+00:00')])
            with self.assertRaises(raw_restore.RestoreError) as caught:
                list(raw_restore.read_day(DAY, d))
            self.assertIn('sightings-2026-12-10.jsonl.gz 第 2 行', str(caught.exception))
            self.assertIn('唔屬於呢日', str(caught.exception))

            path = raw_archive.archive_path(DAY, d)
            with gzip.open(path, 'wt', encoding='utf-8') as f:
                f.write('{"id": 1, "seen_at": "2026-12-10T05:00:00.000001+00:00"}\n{壞咗\n')
            with self.assertRaises(raw_restore.RestoreError) as caught:
                list(raw_restore.read_day(DAY, d))
            self.assertIn('第 2 行', str(caught.exception))

            path.unlink()
            write_archive(d, DAY, day_rows(DAY, 50))
            path.write_bytes(path.read_bytes()[:-20])   # gzip 斷咗尾
            with self.assertRaises(raw_restore.RestoreError):
                list(raw_restore.read_day(DAY, d))

            with self.assertRaises(raw_restore.RestoreError):   # 冇呢日嘅檔
                list(raw_restore.read_day(date(2026, 12, 1), d))

    def test_冇指定日子就睇保留期入面到最新存檔為止(self):
        with tempfile.TemporaryDirectory() as d:
            self.assertEqual(raw_restore.default_range(NOW, d), [])
            write_archive(d, date(2026, 10, 3), [])
            write_archive(d, DAY, [])
            days = raw_restore.default_range(NOW, d)
        # 30 日前嗰日（保留期界線嗰日仲有半日喺 MySQL）到最新嗰個存檔
        self.assertEqual((days[0], days[-1], len(days)), (date(2026, 11, 12), DAY, 29))
        self.assertEqual(raw_restore.oldest_kept_day(NOW), date(2026, 11, 12))
        # 用 UTC 日：JST 朝早仲係 UTC 尋日
        early = datetime(2026, 12, 12, 8, 0, tzinfo=timezone(timedelta(hours=9)))
        self.assertEqual(raw_restore.oldest_kept_day(early), date(2026, 11, 11))
        self.assertEqual(raw_restore.day_range(DAY, DAY), [DAY])
        self.assertEqual(raw_restore.day_range(DAY, DAY - timedelta(days=1)), [])

    def test_邊啲日子會寫(self):
        old, edge, held, missing = date(2026, 11, 11), date(2026, 11, 12), date(2026, 12, 9), date(2026, 12, 8)
        with tempfile.TemporaryDirectory() as d:
            for day in (old, edge, held, DAY):
                write_archive(d, day, day_rows(day, 3))
            db = FakeRawDB(day_rows(held, 1, first_id=900))   # MySQL 嗰日得一行都算有
            days = [old, edge, missing, held, DAY]
            got = raw_restore.plan(db, days, NOW, archive_dir=d)
            self.assertEqual([(item['day'], item['action']) for item in got], [
                ('2026-11-11', 'expired'), ('2026-11-12', 'restore'), ('2026-12-08', 'no_file'),
                ('2026-12-09', 'has_rows'), ('2026-12-10', 'restore')])
            self.assertEqual(got[3]['db_rows'], 1)
            self.assertEqual(got[4]['db_rows'], 0)
            self.assertEqual(got[4]['file_bytes'], raw_archive.archive_path(DAY, d).stat().st_size)
            self.assertNotIn('db_rows', got[2])
            # include_expired：過咗保留期都寫，但有 row 嘅日子照樣唔掂
            again = raw_restore.plan(db, days, NOW, include_expired=True, archive_dir=d)
            self.assertEqual([item['action'] for item in again],
                             ['restore', 'restore', 'no_file', 'has_rows', 'restore'])
        self.assertFalse(db.batches)   # plan 淨係讀

    def test_寫入用返原本嘅_id_分批寫_寫完對數(self):
        with tempfile.TemporaryDirectory() as d, mock.patch.object(raw_restore, 'CHUNK', 2):
            write_archive(d, DAY, day_rows(DAY, 5, first_id=41))
            db = FakeRawDB(day_rows(date(2026, 12, 9), 2, first_id=10))
            self.assertEqual(raw_restore.restore_day(db, DAY, archive_dir=d), 5)
        self.assertEqual(db.batches, [2, 2, 1])
        self.assertEqual(sorted(row['id'] for row in db.rows), [10, 11, 41, 42, 43, 44, 45])
        restored = next(row for row in db.rows if row['id'] == 41)
        self.assertEqual(restored['seen_at'], '2026-12-10T00:00:00.000001+00:00')
        self.assertEqual(json.loads(restored['raw_json']), {'hex': 'abc123', 'n': 41})
        insert = next(sql for sql in db.statements if sql.startswith('INSERT'))
        self.assertEqual(insert.count('%s'), len(raw_archive.COLUMNS))
        self.assertIn('(id, seen_at, ', insert)
        self.assertEqual(db.saved, [row for row in db.rows if row['id'] < 20])   # 冇 commit：由 caller 包

    def test_id_撞咗就_raise_改用新_id_就得(self):
        with tempfile.TemporaryDirectory() as d:
            write_archive(d, DAY, day_rows(DAY, 3, first_id=10))
            db = FakeRawDB(day_rows(date(2026, 12, 9), 2, first_id=11))   # 11、12 俾第二日用咗
            with self.assertRaises(IntegrityError):
                raw_restore.restore_day(db, DAY, archive_dir=d)
            db.rollback()
            self.assertEqual(len(db.rows), 2)
            self.assertEqual(raw_restore.restore_day(db, DAY, new_ids=True, archive_dir=d), 3)
        insert = [sql for sql in db.statements if sql.startswith('INSERT')][-1]
        self.assertIn('(seen_at, receiver_name, ', insert)
        self.assertEqual(insert.count('%s'), len(raw_archive.COLUMNS) - 1)
        self.assertEqual(sorted(row['id'] for row in db.rows), [11, 12, 100001, 100002, 100003])

    def test_寫完數唔啱就_raise(self):
        with tempfile.TemporaryDirectory() as d:
            write_archive(d, DAY, day_rows(DAY, 3))
            db = FakeRawDB()
            with mock.patch.object(raw_restore, 'count_rows', return_value=2):
                with self.assertRaises(raw_restore.RestoreError) as caught:
                    raw_restore.restore_day(db, DAY, archive_dir=d)
            self.assertIn('寫入 3 行，但 MySQL 數到 2 行', str(caught.exception))
            # 多咗都唔啱（嗰日本身有 row，或者有其他嘢同時寫緊）
            with mock.patch.object(raw_restore, 'count_rows', return_value=4):
                with self.assertRaises(raw_restore.RestoreError):
                    raw_restore.restore_day(FakeRawDB(), DAY, archive_dir=d)


class RestoreRawArchiveCommandTests(SimpleTestCase):
    """`manage.py restore_raw_archive`：預設唔寫，--apply 先寫，出錯回非 0。"""

    def _run(self, db, folder, *args):
        out, err = StringIO(), StringIO()
        fake_connection = mock.Mock()
        fake_connection.cursor.return_value = db
        fake_transaction = mock.Mock()
        fake_transaction.atomic.side_effect = contextlib.nullcontext
        with mock.patch.object(raw_archive, 'ARCHIVE_DIR', Path(folder)), \
                mock.patch.object(restore_command, 'connection', fake_connection), \
                mock.patch.object(restore_command, 'transaction', fake_transaction), \
                mock.patch.object(restore_command, 'datetime', mock.Mock(now=mock.Mock(return_value=NOW))):
            call_command('restore_raw_archive', *args, stdout=out, stderr=err)
        return [json.loads(line) for line in out.getvalue().splitlines()], err.getvalue(), fake_transaction

    def test_預設淨係預覽(self):
        with tempfile.TemporaryDirectory() as d:
            write_archive(d, DAY, day_rows(DAY, 4))
            write_archive(d, date(2026, 12, 9), day_rows(date(2026, 12, 9), 2, first_id=50))
            db = FakeRawDB(day_rows(date(2026, 12, 9), 2, first_id=50))
            lines, err, transaction = self._run(db, d)
        self.assertEqual(db.batches, [])
        transaction.atomic.assert_not_called()
        self.assertEqual(lines[-1], {'event': 'summary', 'applied': False, 'days': 29, 'restored_days': 0,
                                     'restored_rows': 0, 'to_restore': 1, 'has_rows': 1, 'expired': 0,
                                     'no_file': 27})
        self.assertEqual(lines[-2]['action'], 'restore')
        self.assertNotIn('rows', lines[-2])
        self.assertIn('--apply', err)

    def test_apply_先寫_每日一個_transaction(self):
        with tempfile.TemporaryDirectory() as d:
            write_archive(d, DAY, day_rows(DAY, 4))
            write_archive(d, date(2026, 12, 9), day_rows(date(2026, 12, 9), 2, first_id=50))
            db = FakeRawDB()
            lines, err, transaction = self._run(db, d, '--from', '2026-12-09', '--to', '2026-12-10', '--apply')
        self.assertEqual(len(db.rows), 6)
        self.assertEqual(transaction.atomic.call_count, 2)
        self.assertEqual([(line['day'], line['rows']) for line in lines[:-1]],
                         [('2026-12-09', 2), ('2026-12-10', 4)])
        self.assertEqual((lines[-1]['restored_days'], lines[-1]['restored_rows'], lines[-1]['applied']),
                         (2, 6, True))
        self.assertEqual(err, '')

    def test_過咗保留期要加_include_expired(self):
        old = date(2026, 10, 3)
        with tempfile.TemporaryDirectory() as d:
            write_archive(d, old, day_rows(old, 2))
            db = FakeRawDB()
            lines, _, _ = self._run(db, d, '--from', '2026-10-03', '--to', '2026-10-03', '--apply')
            self.assertEqual((lines[0]['action'], lines[-1]['expired'], len(db.rows)), ('expired', 1, 0))
            lines, _, _ = self._run(db, d, '--from', '2026-10-03', '--to', '2026-10-03', '--apply',
                                    '--include-expired')
        self.assertEqual((lines[0]['rows'], len(db.rows)), (2, 2))

    def test_id_撞咗叫你用_new_ids(self):
        with tempfile.TemporaryDirectory() as d:
            write_archive(d, DAY, day_rows(DAY, 3, first_id=10))
            db = FakeRawDB(day_rows(date(2026, 12, 9), 1, first_id=11))
            with self.assertRaises(CommandError) as caught:
                self._run(db, d, '--from', '2026-12-10', '--to', '2026-12-10', '--apply')
            self.assertIn('--new-ids', str(caught.exception))
            lines, _, _ = self._run(FakeRawDB(day_rows(date(2026, 12, 9), 1, first_id=11)), d,
                                    '--from', '2026-12-10', '--to', '2026-12-10', '--apply', '--new-ids')
        self.assertEqual(lines[-1]['restored_rows'], 3)

    def test_壞存檔_亂寫日子_冇存檔都回非零(self):
        with tempfile.TemporaryDirectory() as d:
            with self.assertRaises(CommandError) as caught:
                self._run(FakeRawDB(), d)
            self.assertIn('未有 raw 存檔', str(caught.exception))
            with self.assertRaises(CommandError):
                self._run(FakeRawDB(), d, '--from', '2026-12-10')   # 冇存檔又淨係得一邊
            write_archive(d, DAY, [raw_row(1, '2026-12-11T00:00:00.000001+00:00')])
            with self.assertRaises(CommandError) as caught:
                self._run(FakeRawDB(), d, '--apply')
            self.assertIn('2026-12-10 冇寫入', str(caught.exception))
            with self.assertRaises(CommandError) as caught:
                self._run(FakeRawDB(), d, '--from', '2026-12-11', '--to', '2026-12-10')
            self.assertIn('遲過', str(caught.exception))
            with self.assertRaises(CommandError):
                self._run(FakeRawDB(), d, '--from', '10-12-2026')


GOOD_DUMP = b'CREATE TABLE t (id int);\nINSERT INTO t VALUES (1);\n-- Dump completed on 2026-12-12\n'
LIVE_TABLES = ['aircraft_passes', 'aircraft_registry_cache', 'callsign_routes', 'sightings_raw']
SECRET = 'not-the-real-password'


def plane_history(container='live-mysql', **backup):
    return {'mysql': {'user': 'plane_history', 'password': SECRET, 'database': 'plane_history'},
            'backup': {'container': container, 'docker_bin': '/fake/docker', **backup}}


class FakeDocker:
    """假 docker：記低每個指令同環境變數，照劇本回答。"""

    def __init__(self, ready_after=1, exists='', load_rc=0, port_line='127.0.0.1:49153', dump=GOOD_DUMP,
                 exec_error=''):
        self.calls = []        # (argv, env)
        self.loaded = []       # 灌入演習 container 嘅內容
        self.pings = 0
        self.ready_after = ready_after
        self.exists = exists
        self.load_rc = load_rc
        self.port_line = port_line
        self.dump = dump
        self.exec_error = exec_error

    def run(self, argv, env=None, capture_output=True, text=True, timeout=None):
        self.calls.append((argv, env))
        verb = argv[1]
        done = mock.Mock(returncode=0, stdout='', stderr='')
        if verb == 'ps':
            done.stdout = self.exists
        elif verb == 'exec':
            self.pings += 1
            if self.pings < self.ready_after:
                done.returncode, done.stderr = 1, self.exec_error
        elif verb == 'port':
            done.stdout = self.port_line + '\n'
        return done

    def popen(self, argv, env=None, stdin=None, stdout=None, stderr=None):
        self.calls.append((argv, env))
        proc = mock.Mock()
        if 'mysqldump' in argv:   # 即場 dump：maintenance._write_dump 讀 stdout
            proc.stdout = BytesIO(self.dump)
            proc.wait.return_value = 0
            return proc
        received = BytesIO()
        proc.stdin = mock.Mock(write=received.write, close=mock.Mock())
        proc.wait.side_effect = lambda: (self.loaded.append(received.getvalue()), self.load_rc)[1]
        if self.load_rc:
            stderr.write(f'ERROR 1045: Access denied (using password {env["MYSQL_PWD"]})'.encode())
        return proc

    def verbs(self):
        return [argv[1] for argv, _ in self.calls]


class RestoreDrillTests(SimpleTestCase):
    """`restore_drill.run_drill`：開臨時 container、灌備份、驗、刪；現有嘅 container 一下都唔掂。"""

    def _files(self, folder):
        dump = Path(folder) / 'plane_history-20261212T041500Z.sql.gz'
        tail = Path(folder) / 'plane_history-20261212T041500Z.raw-tail.sql.gz'
        dump.write_bytes(gzip.compress(b'-- main dump\n'))
        tail.write_bytes(gzip.compress(b'-- raw tail\n'))
        return dump, tail

    def _db(self, rows=()):
        return FakeRawDB(rows, tables=LIVE_TABLES, counts={'aircraft_passes': 5, 'aircraft_registry_cache': 3},
                         newest_pass='2026-12-12T04:10:00.000000+00:00')

    GOOD_RECORD = {'at': '2026-12-01T00:00:00+00:00', 'ok': True}

    def _previous(self, folder):
        """擺一份「上次做過、成功」嘅結果；未開始就停咗嘅演習唔應該改到佢。"""
        restore_drill.write_record(Path(folder) / 'restore-drill.json', self.GOOD_RECORD)

    def _saved(self, folder):
        return json.loads((Path(folder) / 'restore-drill.json').read_text(encoding='utf-8'))

    def _drill(self, folder, docker, db, config=None, **kwargs):
        connects = []

        def connect(port, password):
            connects.append((port, password))
            return db

        record = restore_drill.run_drill(
            config or plane_history(), LIVE_TABLES, Path(folder) / 'restore-drill.json', now=NOW,
            archive_dir=Path(folder) / 'raw-archive', run=docker.run, popen=docker.popen,
            connect=connect, sleep=lambda seconds: None, **kwargs)
        return record, connects

    def test_成功嗰次_開_灌_驗_刪(self):
        docker, db = FakeDocker(ready_after=3), self._db()
        with tempfile.TemporaryDirectory() as d:
            dump, tail = self._files(d)
            write_archive(Path(d) / 'raw-archive', DAY, day_rows(DAY, 4))
            record, connects = self._drill(d, docker, db, dump=dump, tail=tail)
            saved = json.loads((Path(d) / 'restore-drill.json').read_text(encoding='utf-8'))
        self.assertTrue(record['ok'], record)
        self.assertEqual(record, saved)
        self.assertEqual(record['problems'], [])
        self.assertEqual((record['at'], record['source'], record['dump'], record['raw_tail']),
                         ('2026-12-12T04:30:00+00:00', 'file', dump.name, tail.name))
        self.assertEqual((record['tables'], record['aircraft_passes'], record['newest_pass_lag_hours']),
                         (4, 5, 0.1))
        self.assertEqual(record['raw_archive'], [{'day': '2026-12-10', 'archive_rows': 4}])
        self.assertEqual(record['sql_bytes'], len(b'-- main dump\n') + len(b'-- raw tail\n'))
        self.assertNotIn(str(d), json.dumps(record))   # 淨係記檔名，唔記路徑
        # 次序：睇有冇同名 → 開 → 等起好（ping 三次）→ 問 port → 灌兩個檔 → 刪
        self.assertEqual(docker.verbs(), ['ps', 'run', 'exec', 'exec', 'exec', 'port', 'exec', 'exec', 'rm'])
        self.assertEqual(docker.loaded, [b'-- main dump\n', b'-- raw tail\n'])
        self.assertTrue(db.closed)

        names = set()
        for argv, _ in docker.calls:
            self.assertEqual(argv[0], '/fake/docker')
            # 密碼（演習嘅同現有 DB 嘅）唔入 argv
            password = connects[0][1]
            self.assertFalse(any(password in part or SECRET in part for part in argv), argv)
            self.assertNotIn('live-mysql', argv)   # 現有嘅 DB container 一下都冇掂
            names.update(part for part in argv if part.startswith(restore_drill.PREFIX))
        self.assertEqual(len(names), 1)
        name = names.pop()
        self.assertEqual(connects, [(49153, connects[0][1])])
        self.assertEqual(len(connects[0][1]), 32)

        run_argv, run_env = docker.calls[1]
        self.assertEqual(run_argv[1:6], ['run', '-d', '--rm', '--pull', 'never'])
        for part in ('--memory', '--cpus', '127.0.0.1::3306', 'MYSQL_ROOT_PASSWORD', 'mysql:8.4',
                     'MYSQL_DATABASE=plane_history', '--collation-server=utf8mb4_unicode_ci'):
            self.assertIn(part, run_argv)
        self.assertEqual(run_argv[run_argv.index('--name') + 1], name)
        self.assertEqual(run_env['MYSQL_ROOT_PASSWORD'], connects[0][1])
        load_argv, load_env = docker.calls[6]
        self.assertEqual(load_argv[1:6], ['exec', '-i', '-e', 'MYSQL_PWD', name])
        self.assertEqual(load_argv[-1], 'plane_history')
        self.assertEqual(load_env['MYSQL_PWD'], connects[0][1])
        self.assertEqual(docker.calls[-1][0][1:], ['rm', '-f', '-v', name])

    def test_驗到有問題就唔算成功_照樣記低同刪_container(self):
        docker = FakeDocker()
        db = FakeRawDB(tables=LIVE_TABLES[:2], counts={'aircraft_passes': 0, 'aircraft_registry_cache': 3})
        with tempfile.TemporaryDirectory() as d:
            dump, _ = self._files(d)
            record, _ = self._drill(d, docker, db, dump=dump)
            self.assertEqual(self._saved(d), record)
        self.assertFalse(record['ok'])
        self.assertEqual(record['problems'], ['還原之後冇咗呢啲表：callsign_routes', 'aircraft_passes 還原之後係空嘅',
                                              '冇 sightings_raw 表：主 dump 唔包佢，要連 raw tail 一齊還原'])
        self.assertEqual((record['tables'], record['aircraft_passes']), (2, 0))
        self.assertNotIn('not_run', record)
        self.assertEqual(docker.verbs()[-1], 'rm')

    def test_冇指定備份檔就即場_dump_做完唔留低(self):
        docker, db = FakeDocker(), self._db()
        with tempfile.TemporaryDirectory() as d:
            (Path(d) / 'raw-archive').mkdir()
            real = tempfile.TemporaryDirectory   # 暫存目錄開喺 d 入面，睇得到做完有冇刪
            with mock.patch.object(restore_drill.tempfile, 'TemporaryDirectory',
                                   side_effect=lambda prefix: real(dir=d, prefix=prefix)):
                record, _ = self._drill(d, docker, db, config=plane_history(drill_image='mysql:9.9'))
            left = sorted(p.name for p in Path(d).iterdir())
        self.assertTrue(record['ok'], record)
        self.assertEqual((record['source'], record['dump'], record['raw_tail']),
                         ('fresh', 'plane_history-20261212T043000Z.sql.gz',
                          'plane_history-20261212T043000Z.raw-tail.sql.gz'))
        self.assertEqual(record['note'], restore_drill.FRESH_NOTE)   # 講明冇驗到放喺第二度嗰份備份
        self.assertIn('--dump', record['note'])
        self.assertEqual(left, ['raw-archive', 'restore-drill.json'])   # 暫存嘅 dump 刪咗
        self.assertEqual(docker.loaded, [GOOD_DUMP, GOOD_DUMP])
        # 現有嘅 container 淨係用嚟 mysqldump（讀），而且係頭兩個指令
        touching = [argv for argv, _ in docker.calls if 'live-mysql' in argv]
        self.assertEqual(len(touching), 2)
        self.assertTrue(all('mysqldump' in argv and '--single-transaction' in argv for argv in touching))
        self.assertEqual([argv for argv, _ in docker.calls[:2]], touching)
        self.assertEqual(touching[1][-1], 'sightings_raw')
        self.assertEqual(docker.calls[0][1]['MYSQL_PWD'], SECRET)
        self.assertIn('mysql:9.9', docker.calls[3][0])

    def test_冇設定_container_又冇備份檔就做唔到(self):
        docker = FakeDocker()
        with tempfile.TemporaryDirectory() as d:
            record, connects = self._drill(d, docker, self._db(), config=plane_history(container=''))
            self.assertFalse((Path(d) / 'restore-drill.json').exists())   # 未開始：唔寫結果檔
        self.assertEqual((record['ok'], record['not_run']), (False, True))
        self.assertIn('--dump', record['problems'][0])
        self.assertEqual((docker.calls, connects), ([], []))

    def test_即場_dump_失敗就唔開_container(self):
        docker = FakeDocker(dump=b'CREATE TABLE t')   # 冇 Dump completed
        with tempfile.TemporaryDirectory() as d:
            (Path(d) / 'raw-archive').mkdir()
            self._previous(d)
            record, _ = self._drill(d, docker, self._db())
            self.assertEqual(self._saved(d), self.GOOD_RECORD)
        self.assertEqual((record['ok'], record['not_run']), (False, True))
        self.assertIn('即場 dump 失敗', record['problems'][0])
        self.assertNotIn('run', docker.verbs())
        self.assertNotIn('rm', docker.verbs())

    def test_搵唔到備份檔就乜都唔做(self):
        docker = FakeDocker()
        with tempfile.TemporaryDirectory() as d:
            dump, tail = self._files(d)
            tail.unlink()
            self._previous(d)
            record, _ = self._drill(d, docker, self._db(), dump=dump, tail=tail)
            self.assertEqual(record['problems'], [f'搵唔到備份檔：{tail.name}'])
            record, _ = self._drill(d, docker, self._db(), dump=Path(d) / 'nope.sql.gz')
            self.assertEqual(self._saved(d), self.GOOD_RECORD)   # 打錯路徑唔會令上次嘅結果變「失敗」
        self.assertEqual((record['ok'], record['not_run'], docker.calls), (False, True, []))

    def test_已經有其他演習_container_就唔開亦唔刪(self):
        # 另一個演習行緊，或者上次中途俾人殺咗留低：唔係今次開嘅嘢，唔會自動刪
        docker = FakeDocker(exists='plane-history-restore-drill-0badc0de\nplane-history-restore-drill-1\n')
        with tempfile.TemporaryDirectory() as d:
            dump, _ = self._files(d)
            self._previous(d)
            record, connects = self._drill(d, docker, self._db(), dump=dump)
            self.assertEqual(self._saved(d), self.GOOD_RECORD)
        self.assertEqual((record['ok'], record['not_run']), (False, True))
        self.assertIn('已經有演習 container：plane-history-restore-drill-0badc0de、plane-history-restore-drill-1',
                      record['problems'][0])
        self.assertIn('docker rm -f -v', record['problems'][0])
        self.assertEqual((docker.verbs(), connects), (['ps'], []))
        self.assertEqual(docker.calls[0][0][1:], ['ps', '-a', '--filter', 'name=^plane-history-restore-drill-',
                                                  '--format', '{{.Names}}'])

    def test_冇指定備份檔就用_backup_dir_最新嗰份(self):
        docker, db = FakeDocker(), self._db()
        with tempfile.TemporaryDirectory() as d:
            backups = Path(d) / 'backups'
            backups.mkdir()
            for stamp in ('20261210T193000Z', '20261211T193000Z'):
                (backups / f'plane_history-{stamp}.sql.gz').write_bytes(gzip.compress(f'-- {stamp}\n'.encode()))
            (backups / 'plane_history-20261210T193000Z.raw-tail.sql.gz').write_bytes(gzip.compress(b'-- old\n'))
            (backups / 'notes.txt').write_text('唔關事', encoding='utf-8')
            config = plane_history(dir=str(backups))
            record, _ = self._drill(d, docker, db, config=config)
            # 最新嗰份冇 raw tail：照做，唔會攞錯舊嗰份嘅 tail
            self.assertEqual((record['source'], record['dump']), ('backup_dir', 'plane_history-20261211T193000Z.sql.gz'))
            self.assertNotIn('raw_tail', record)
            self.assertNotIn('note', record)
            self.assertEqual(docker.loaded, [b'-- 20261211T193000Z\n'])
            self.assertFalse(any('mysqldump' in argv for argv, _ in docker.calls))   # 冇即場 dump

            tail = backups / 'plane_history-20261211T193000Z.raw-tail.sql.gz'
            tail.write_bytes(gzip.compress(b'-- new tail\n'))
            self.assertEqual(maintenance.tail_for(backups / 'plane_history-20261211T193000Z.sql.gz'), tail)
            docker = FakeDocker()
            record, _ = self._drill(d, docker, self._db(), config=config)
            self.assertEqual((record['ok'], record['raw_tail']), (True, tail.name))
            self.assertEqual(docker.loaded, [b'-- 20261211T193000Z\n', b'-- new tail\n'])
            self.assertEqual(sorted(p.name for p in backups.iterdir()), [
                'notes.txt', 'plane_history-20261210T193000Z.raw-tail.sql.gz',
                'plane_history-20261210T193000Z.sql.gz', 'plane_history-20261211T193000Z.raw-tail.sql.gz',
                'plane_history-20261211T193000Z.sql.gz'])   # 備份目錄一樣嘢都冇郁

            # backup.dir 未有備份：即場 dump；目錄唔見咗：停低
            empty = Path(d) / 'empty'
            empty.mkdir()
            (Path(d) / 'raw-archive').mkdir()
            record, _ = self._drill(d, FakeDocker(), self._db(), config=plane_history(dir=str(empty)))
            self.assertEqual((record['ok'], record['source']), (True, 'fresh'))
            docker = FakeDocker()
            record, _ = self._drill(d, docker, self._db(), config=plane_history(dir=str(Path(d) / 'gone')))
            self.assertIn('讀唔到備份目錄', record['problems'][0])
            self.assertEqual(docker.calls, [])

    def test_灌唔入_起唔到_驗嗰陣出錯都會刪走_container(self):
        with tempfile.TemporaryDirectory() as d:
            dump, tail = self._files(d)

            self._previous(d)
            docker = FakeDocker(load_rc=1)
            record, connects = self._drill(d, docker, self._db(), dump=dump, tail=tail)
            self.assertFalse(record['ok'])
            self.assertNotIn('not_run', record)
            self.assertEqual(self._saved(d), record)                 # 開咗 container 之後先失敗：記低
            self.assertIn(f'灌入 {dump.name} 失敗（rc=1）', record['problems'][0])
            self.assertIn('<password>', record['problems'][0])       # 密碼唔會出現喺結果度
            self.assertEqual((docker.verbs()[-1], connects), ('rm', []))
            self.assertEqual(docker.verbs().count('exec'), 2)       # ping 一次、灌一次；tail 冇灌

            docker = FakeDocker(load_rc=137)                          # container 俾系統殺咗
            record, _ = self._drill(d, docker, self._db(), dump=dump)
            self.assertIn('演習 container 死咗：記憶體上限 768m 唔夠？', record['problems'][0])
            self.assertEqual(docker.verbs()[-1], 'rm')

            docker = FakeDocker(ready_after=10 ** 9)
            with mock.patch.object(restore_drill, 'READY_TIMEOUT', 0):
                record, _ = self._drill(d, docker, self._db(), dump=dump)
            self.assertIn('都未起好', record['problems'][0])
            self.assertEqual(docker.verbs(), ['ps', 'run', 'rm'])

            docker = FakeDocker(ready_after=5, exec_error='Error response from daemon: No such container: x')
            record, _ = self._drill(d, docker, self._db(), dump=dump)
            self.assertIn('一開就死咗', record['problems'][0])
            self.assertEqual(docker.verbs(), ['ps', 'run', 'exec', 'rm'])

            docker = FakeDocker(port_line='0.0.0.0:3306')            # 唔係淨係開俾本機：唔連
            record, connects = self._drill(d, docker, self._db(), dump=dump)
            self.assertIn('port', record['problems'][0])
            self.assertEqual((docker.verbs()[-1], connects), ('rm', []))

            docker, db = FakeDocker(), self._db()
            db.tables = None                                         # SHOW TABLES 會爆
            record, _ = self._drill(d, docker, db, dump=dump)
            self.assertIn('驗證還原出嚟嘅 DB 嗰陣出錯', record['problems'][0])
            self.assertEqual(docker.verbs()[-1], 'rm')
            self.assertTrue(db.closed)

            docker = FakeDocker()
            dump.write_bytes(dump.read_bytes()[:-5])                 # 備份檔斷咗尾
            record, _ = self._drill(d, docker, self._db(), dump=dump)
            self.assertIn(f'備份檔 {dump.name} 讀唔到', record['problems'][0])
            self.assertEqual(docker.verbs()[-1], 'rm')

    def test_docker_行唔到唔會_raise(self):
        def broken(argv, **kwargs):
            raise subprocess.TimeoutExpired(argv, 60)

        with tempfile.TemporaryDirectory() as d:
            dump, _ = self._files(d)
            record = restore_drill.run_drill(plane_history(), LIVE_TABLES, Path(d) / 'restore-drill.json',
                                             dump=dump, now=NOW, run=broken, popen=None, connect=None)
            self.assertFalse((Path(d) / 'restore-drill.json').exists())
        self.assertEqual((record['ok'], record['not_run']), (False, True))
        self.assertIn('docker ps 行唔到', record['problems'][0])

    def test_開唔到_container_都算做過_記低失敗(self):
        class NoImage(FakeDocker):
            def run(self, argv, **kwargs):
                done = super().run(argv, **kwargs)
                if argv[1] == 'run':
                    done.returncode, done.stderr = 125, 'Unable to find image locally'
                return done

        docker = NoImage()
        with tempfile.TemporaryDirectory() as d:
            dump, _ = self._files(d)
            self._previous(d)
            record, _ = self._drill(d, docker, self._db(), dump=dump)
            self.assertEqual(self._saved(d), record)
        self.assertFalse(record['ok'])
        self.assertNotIn('not_run', record)
        self.assertIn('docker run 失敗（rc=125）：Unable to find image locally', record['problems'][0])
        self.assertEqual(docker.verbs(), ['ps', 'run', 'rm'])   # 開唔成都照清一次

    def test_淨係開同刪演習專用嘅名(self):
        docker = FakeDocker()
        for call in (lambda: restore_drill.check_free('/fake/docker', 'live-mysql', docker.run),
                     lambda: restore_drill.start('/fake/docker', 'live-mysql', 'pw', 'mysql:8.4', docker.run),
                     lambda: restore_drill.load('/fake/docker', 'live-mysql', 'pw', 'x.sql.gz', docker.popen)):
            with self.assertRaises(restore_drill.DrillError):
                call()
        restore_drill.remove('/fake/docker', 'live-mysql', docker.run)
        self.assertEqual(docker.calls, [])
        self.assertTrue(restore_drill.PREFIX.startswith('plane-history-restore-drill'))


class RestoreDrillVerifyTests(SimpleTestCase):
    """`restore_drill.verify`：還原出嚟嘅 DB 有冇問題。"""

    DUMPED = datetime(2026, 12, 12, 4, 15, tzinfo=timezone.utc)

    def _db(self, rows=(), tables=LIVE_TABLES, passes=5, registry=3, newest='2026-12-12T04:10:00.000000+00:00'):
        return FakeRawDB(rows, tables=list(tables), newest_pass=newest,
                         counts={'aircraft_passes': passes, 'aircraft_registry_cache': registry})

    def test_冇咗表_空表_資料太舊(self):
        with tempfile.TemporaryDirectory() as d:
            db = self._db(tables=['aircraft_passes', 'sightings_raw', 'extra'], passes=0)
            facts, problems = restore_drill.verify(db, LIVE_TABLES, self.DUMPED, archive_dir=d)
            self.assertEqual(problems, ['還原之後冇咗呢啲表：aircraft_registry_cache、callsign_routes',
                                        'aircraft_passes 還原之後係空嘅'])
            self.assertEqual(facts, {'tables': 3, 'aircraft_passes': 0, 'raw_archive': []})

            db = self._db(newest='2026-12-10T04:14:59.000000+00:00', registry=0)
            facts, problems = restore_drill.verify(db, LIVE_TABLES, self.DUMPED, archive_dir=d)
            self.assertEqual(problems, ['aircraft_registry_cache 還原之後係空嘅',
                                        '備份入面最新嘅 pass 比備份時間舊 48 小時'])
            self.assertEqual(facts['newest_pass_lag_hours'], 48.0)
            # 啱啱 48 小時唔算
            db = self._db(newest='2026-12-10T04:15:00.000000+00:00')
            self.assertEqual(restore_drill.verify(db, LIVE_TABLES, self.DUMPED, archive_dir=d)[1], [])

    def test_冇_sightings_raw_就叫你連_raw_tail_一齊還原(self):
        with tempfile.TemporaryDirectory() as d:
            write_archive(d, DAY, day_rows(DAY, 2))
            db = self._db(tables=['aircraft_passes', 'aircraft_registry_cache', 'callsign_routes'])
            facts, problems = restore_drill.verify(db, LIVE_TABLES, self.DUMPED, archive_dir=d)
        self.assertEqual(len(problems), 1)
        self.assertIn('raw tail', problems[0])
        self.assertNotIn('raw_archive', facts)
        self.assertEqual(db.batches, [])

    def test_raw_存檔喺演習_DB_重寫一次(self):
        days = [date(2026, 12, 8), date(2026, 12, 9), DAY]
        with tempfile.TemporaryDirectory() as d:
            for n, day in enumerate(days):
                write_archive(d, day, day_rows(day, 3, first_id=10 * (n + 1)))
            # 備份入面：12-09 齊（3 行）、12-10 冇（主 dump ＋ raw tail 嘅情況）；另外有今日嘅 row
            today = raw_row(99, '2026-12-12T01:00:00.000001+00:00')
            db = self._db(day_rows(days[1], 3, first_id=20) + [today])
            facts, problems = restore_drill.verify(db, LIVE_TABLES, self.DUMPED, raw_days=2, archive_dir=d)
        self.assertEqual(problems, [])
        self.assertEqual(facts['raw_archive'], [{'day': '2026-12-09', 'archive_rows': 3, 'dump_rows': 3},
                                               {'day': '2026-12-10', 'archive_rows': 3}])
        self.assertEqual(sorted(row['id'] for row in db.rows), [20, 21, 22, 30, 31, 32, 99])
        self.assertEqual(db.saved, db.rows)   # commit 咗
        self.assertEqual(sum(sql.startswith('DELETE') for sql in db.statements), 1)

    def test_存檔少過備份先算問題_多過唔算(self):
        with tempfile.TemporaryDirectory() as d:
            write_archive(d, DAY, day_rows(DAY, 3, first_id=30))
            more = self._db(day_rows(DAY, 5, first_id=30))
            facts, problems = restore_drill.verify(more, LIVE_TABLES, self.DUMPED, archive_dir=d)
            self.assertEqual(problems, ['2026-12-10 嘅 raw 存檔得 3 行，備份入面有 5 行（存檔少咗）'])
            self.assertEqual(facts['raw_archive'], [{'day': '2026-12-10', 'archive_rows': 3, 'dump_rows': 5}])
            fewer = self._db(day_rows(DAY, 2, first_id=30))
            self.assertEqual(restore_drill.verify(fewer, LIVE_TABLES, self.DUMPED, archive_dir=d)[1], [])

    def test_壞存檔算問題_演習_DB_嗰日還原返原狀(self):
        with tempfile.TemporaryDirectory() as d:
            write_archive(d, DAY, day_rows(DAY, 30, first_id=30))
            path = raw_archive.archive_path(DAY, d)
            path.write_bytes(path.read_bytes()[:-12])
            db = self._db(day_rows(DAY, 4, first_id=30))
            facts, problems = restore_drill.verify(db, LIVE_TABLES, self.DUMPED, archive_dir=d)
        self.assertEqual(len(problems), 1)
        self.assertIn('sightings-2026-12-10.jsonl.gz', problems[0])
        self.assertEqual(facts['raw_archive'][0]['error'], problems[0])
        self.assertEqual(len(db.rows), 4)   # rollback：刪咗嗰啲返返嚟

    def test_存檔嘅_id_撞咗備份入面其他日子嘅_row(self):
        with tempfile.TemporaryDirectory() as d:
            write_archive(d, date(2026, 12, 9), day_rows(date(2026, 12, 9), 2, first_id=20))
            write_archive(d, DAY, day_rows(DAY, 3, first_id=30))
            # 備份入面今日有一行用咗 id 31：同 12-10 嘅存檔撞
            db = self._db([raw_row(31, '2026-12-12T01:00:00.000001+00:00')])
            facts, problems = restore_drill.verify(db, LIVE_TABLES, self.DUMPED, raw_days=2, archive_dir=d)
        self.assertEqual(len(problems), 1)
        self.assertIn('2026-12-10 嘅 raw 存檔寫唔返入去', problems[0])
        self.assertIn('唔係出自同一個 DB', problems[0])
        # 撞咗嗰日成日唔留，另一日照樣驗到
        self.assertEqual(facts['raw_archive'][0], {'day': '2026-12-09', 'archive_rows': 2})
        self.assertEqual(sorted(row['id'] for row in db.rows), [20, 21, 31])

    def test_raw_days_0_就唔驗存檔(self):
        with tempfile.TemporaryDirectory() as d:
            write_archive(d, DAY, day_rows(DAY, 3))
            db = self._db()
            facts, problems = restore_drill.verify(db, LIVE_TABLES, self.DUMPED, raw_days=0, archive_dir=d)
        self.assertEqual((problems, db.batches), ([], []))
        self.assertNotIn('raw_archive', facts)

    def test_備份時間_呢個_project_嘅檔名有寫_其他用修改時間(self):
        with tempfile.TemporaryDirectory() as d:
            ours = Path(d) / 'plane_history-20261212T041500Z.sql.gz'
            other = Path(d) / 'plane_history-20261212-131500.sql.gz'
            for path in (ours, other):
                path.write_bytes(b'x')
            self.assertEqual(restore_drill._dump_time(ours), self.DUMPED)
            stamp = restore_drill._dump_time(other)
        self.assertLess(abs((datetime.now(timezone.utc) - stamp).total_seconds()), 60)

    def test_結果檔寫完讀得返_壞咗當未做過(self):
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / 'restore-drill.json'
            self.assertIsNone(restore_drill.read_record(path))
            restore_drill.write_record(path, {'at': '2026-12-12T04:30:00+00:00', 'ok': True, 'note': '中文'})
            self.assertIn('中文', path.read_text(encoding='utf-8'))
            self.assertEqual(restore_drill.read_record(path)['ok'], True)
            self.assertEqual(path.stat().st_mode & 0o777, 0o644)
            self.assertEqual([p.name for p in Path(d).iterdir()], ['restore-drill.json'])
            path.write_text('[1, 2]', encoding='utf-8')
            self.assertIsNone(restore_drill.read_record(path))
            path.write_text('{壞', encoding='utf-8')
            self.assertIsNone(restore_drill.read_record(path))


class RestoreDrillCommandTests(SimpleTestCase):
    def _run(self, record, *args):
        out = StringIO()
        fake_connection = mock.Mock()
        fake_connection.introspection.table_names.return_value = LIVE_TABLES
        from tracking.management.commands import restore_drill as command

        with mock.patch.object(command, 'connection', fake_connection), \
                mock.patch.object(restore_drill, 'run_drill', return_value=record) as run:
            call_command('restore_drill', *args, stdout=out)
        return out.getvalue(), run

    def test_成功就印結果_失敗回非零(self):
        out, run = self._run({'ok': True, 'problems': [], 'tables': 20}, '--dump', 'a.sql.gz', '--raw-days', '1')
        self.assertEqual(json.loads(out)['tables'], 20)
        args, kwargs = run.call_args
        self.assertEqual(args[1], LIVE_TABLES)
        self.assertEqual(args[2].name, 'restore-drill.json')
        self.assertEqual(args[2].parent.name, 'data')
        self.assertEqual(kwargs, {'dump': 'a.sql.gz', 'tail': None, 'raw_days': 1})
        with self.assertRaises(CommandError) as caught:
            self._run({'ok': False, 'problems': ['灌唔入', '表唔齊']})
        self.assertEqual(str(caught.exception), '還原演習失敗：灌唔入；表唔齊')
        with self.assertRaises(CommandError) as caught:
            self._run({'ok': False, 'not_run': True, 'problems': ['搵唔到備份檔：a.sql.gz']})
        self.assertEqual(str(caught.exception), '還原演習做唔到（未開始，上次嘅結果照留）：搵唔到備份檔：a.sql.gz')

    def test_tail_要同_dump_一齊用(self):
        with self.assertRaises(CommandError):
            self._run({'ok': True, 'problems': []}, '--tail', 'a.raw-tail.sql.gz')
        with self.assertRaises(CommandError):
            self._run({'ok': True, 'problems': []}, '--raw-days', '-1')

    def test_演習期間收到_SIGTERM_SIGHUP_會行清理(self):
        import signal

        from tracking.management.commands import restore_drill as command

        # 先裝自己嘅 handler：之後睇得出演習期間有冇換走、做完有冇還原（唔靠其他 test 留低嘅狀態）
        before = {sig: (lambda *args, _sig=sig: None) for sig in (signal.SIGTERM, signal.SIGHUP)}
        original = {sig: signal.signal(sig, handler) for sig, handler in before.items()}
        self.addCleanup(lambda: [signal.signal(sig, handler) for sig, handler in original.items()])
        seen = {}

        def fake_drill(*args, **kwargs):
            # 預設係即刻死（唔行 finally）；演習期間改做 SystemExit，等刪 container 嗰步行得切
            seen.update({sig: signal.getsignal(sig) for sig in before})
            return {'ok': True, 'problems': []}

        fake_connection = mock.Mock()
        fake_connection.introspection.table_names.return_value = LIVE_TABLES
        with mock.patch.object(command, 'connection', fake_connection), \
                mock.patch.object(restore_drill, 'run_drill', side_effect=fake_drill):
            call_command('restore_drill', stdout=StringIO())
        for sig in before:
            self.assertIsNot(seen[sig], before[sig])
            with self.assertRaises(SystemExit) as caught:
                seen[sig](sig, None)
            self.assertEqual(caught.exception.code, 128 + sig)
            self.assertIs(signal.getsignal(sig), before[sig])   # 做完還原返原本嘅 handler
        # 演習中途出事都還原
        with mock.patch.object(command, 'connection', fake_connection), \
                mock.patch.object(restore_drill, 'run_drill', side_effect=KeyboardInterrupt), \
                self.assertRaises(KeyboardInterrupt):
            call_command('restore_drill', stdout=StringIO())
        self.assertEqual({sig: signal.getsignal(sig) for sig in before}, before)


class RestoreDrillReminderTests(SimpleTestCase):
    """`healthcheck_alert`：有備份但太耐冇驗過還原得返就提。"""

    NOW_T = NOW.timestamp()

    def _cfg(self, **backup):
        return maintenance.backup_settings({'backup': backup})

    def _problem(self, cfg, record):
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / 'restore-drill.json'
            if record is not None:
                path.write_text(json.dumps(record), encoding='utf-8')
            return healthcheck_alert._restore_drill_problem(cfg, self.NOW_T, path)

    def test_預設一百日_寫明零先係唔提(self):
        self.assertEqual(self._cfg()['drill_max_age_days'], 100)
        self.assertEqual(self._cfg(drill_max_age_days=0)['drill_max_age_days'], 0)
        self.assertEqual(self._cfg(drill_max_age_days='45')['drill_max_age_days'], 45)
        self.assertEqual(self._cfg(drill_max_age_days=-3)['drill_max_age_days'], 0)
        self.assertEqual(self._cfg()['drill_image'], 'mysql:8.4')
        self.assertEqual(self._cfg(drill_image=' mysql:9.9 ')['drill_image'], 'mysql:9.9')

    def test_冇備份或者關咗就唔提(self):
        self.assertIsNone(self._problem(self._cfg(), None))
        self.assertIsNone(self._problem(self._cfg(dir='/backup', drill_max_age_days=0), None))

    def test_未做過_上次失敗_太耐冇做(self):
        fresh = {'at': '2026-12-01T00:00:00+00:00', 'ok': True}
        for cfg in (self._cfg(dir='/backup'), self._cfg(external_marker='/var/marker.prom')):
            self.assertIn('未做過還原演習', self._problem(cfg, None))
            self.assertIn('未做過還原演習', self._problem(cfg, {'ok': True}))
            self.assertIn('未做過還原演習', self._problem(cfg, {'at': 'yesterday', 'ok': True}))
            self.assertIsNone(self._problem(cfg, fresh))
            self.assertIn('上次還原演習失敗', self._problem(cfg, {**fresh, 'ok': False}))
            old = {'at': '2026-09-01T00:00:00+00:00', 'ok': True}     # 102 日前
            self.assertIn('還原演習已經 102 日冇做', self._problem(cfg, old))
            self.assertIn('manage.py restore_drill', self._problem(cfg, old))
        self.assertIsNone(self._problem(self._cfg(dir='/backup', drill_max_age_days=120),
                                        {'at': '2026-09-01T00:00:00+00:00', 'ok': True}))

    def test_提醒一星期一次(self):
        self.assertEqual(healthcheck_alert.DRILL_DEDUP_HOURS, 24 * 7)
        self.assertEqual(healthcheck_alert.DRILL_RECORD.name, restore_drill.RECORD_NAME)
