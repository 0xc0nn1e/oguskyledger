"""tracking 純函數 test —— 全部 `SimpleTestCase`，唔掂 DB。

**點解一定要 SimpleTestCase**：`SimpleTestCase.databases` 係空 set，而 Django 個
`DiscoverRunner.get_databases(suite)` 只會 setup 個 suite 真正用到嘅 alias。全部係
SimpleTestCase 嘅話，`manage.py test` **完全唔會 create test database** —— 呢部機
跑緊 live MySQL，亦唔想 `plane_history` user 要有 CREATE 權限。
跑嘅時候 output 應該見到 `Skipping setup of unused database(s)`。

一改成 `TestCase` 就會即刻試 create `test_plane_history`，唔好改。
"""

import tempfile
from datetime import datetime, timedelta, timezone
from io import BytesIO
from pathlib import Path
from unittest import mock

from django.test import SimpleTestCase

from tracking.management.commands import healthcheck_alert
from tracking.services import queries


class PassPipelineTests(SimpleTestCase):
    def test_建立失敗會向排程報錯同保留原始資料(self):
        from django.core.management.base import CommandError
        from tracking.management.commands import ingest_pipeline

        command = ingest_pipeline.Command()
        steps = [('build_passes.py', None, 120, False), ('prune_raw.py', None, 60, True)]
        with mock.patch.object(ingest_pipeline, 'PIPELINE', steps), \
             mock.patch.object(ingest_pipeline, 'run_script', return_value=mock.Mock(returncode=1)) as run, \
             mock.patch.object(command, '_heli_cluster_push') as cluster, \
             mock.patch.object(command.stderr, 'write'):
            with self.assertRaises(CommandError):
                command.handle()
        run.assert_called_once_with('build_passes.py', None, timeout=120)
        cluster.assert_called_once()

    def test_接收正常仍然可以見到_pass_落後(self):
        from datetime import datetime, timedelta, timezone

        latest = datetime.now(timezone.utc)
        with mock.patch.object(healthcheck_alert, 'connection') as db:
            query = db.cursor.return_value.__enter__.return_value
            query.fetchone.return_value = (latest.isoformat(), (latest - timedelta(days=29)).isoformat())
            self.assertEqual(healthcheck_alert._feed_progress(), (0, 29 * 1440, None))
            query.fetchone.return_value = (latest.isoformat(), None)
            self.assertEqual(healthcheck_alert._feed_progress(), (0, None, None))


class Tar1090ProbeTests(SimpleTestCase):
    def test_完整大回應同真正截斷可以分辨(self):
        payload = b'{"aircraft":[' + b'{"hex":"abcdef"},' * 200 + b'{}]}'
        with self.settings(PLANE_HISTORY={'source': {'aircraft_json_url': 'http://receiver.test'}}):
            for data, expected in ((payload, 'ok'), (payload[:2048], 'bad-json')):
                with self.subTest(expected=expected), mock.patch(
                    'urllib.request.urlopen', return_value=BytesIO(data)
                ):
                    self.assertEqual(healthcheck_alert._probe_tar1090()[0], expected)


class CategoryGroupTests(SimpleTestCase):
    """`queries.category_group()` —— /details 個 CAT filter 靠佢分組。"""

    def test_每個已分配_code_都對到自己個_group(self):
        for group, codes in queries.CATEGORY_GROUPS.items():
            for code in codes:
                self.assertEqual(queries.category_group(code), group, msg=f'{code} 應該係 {group}')

    def test_細楷同前後空格都認得(self):
        self.assertEqual(queries.category_group('a7'), 'heli')
        self.assertEqual(queries.category_group('  A7 '), 'heli')

    def test_冇資料一律當_unknown(self):
        for bad in (None, '', '   ', 'A0', 'B0', 'C0', 'B5', 'D1', 'ZZ'):
            self.assertEqual(queries.category_group(bad), 'unknown', msg=f'{bad!r} 應該係 unknown')

    def test_C3_係障礙物唔係地面車(self):
        # queries.py 特別註明過：C3 = Point Obstacle（繫留氣球 / 塔），
        # 唔可以同 C1/C2 地面車混埋。呢個 case 專登守住嗰個註解。
        self.assertEqual(queries.category_group('C3'), 'obstacle')
        self.assertNotIn('C3', queries.CATEGORY_GROUPS['ground'])


class CategoryTableInvariantTests(SimpleTestCase):
    """`CATEGORY_GROUPS` ↔ `_CATEGORY_CODE_TO_GROUP` 嘅結構不變量。"""

    def test_冇_code_出現喺多過一個_group(self):
        seen = {}
        for group, codes in queries.CATEGORY_GROUPS.items():
            for code in codes:
                self.assertNotIn(code, seen, msg=f'{code} 同時喺 {seen.get(code)} 同 {group}')
                seen[code] = group

    def test_反查表同正表一致(self):
        expected = {c: g for g, codes in queries.CATEGORY_GROUPS.items() for c in codes}
        self.assertEqual(queries._CATEGORY_CODE_TO_GROUP, expected)

    def test_unknown_唔可以列_code(self):
        # 'unknown' 係「認唔到」嘅接收桶，一列 code 就會令 category_group 嘅
        # fallback 語意同 /details 個 HAVING NOT IN 查詢對唔上。
        self.assertEqual(queries.CATEGORY_GROUPS['unknown'], ())


class JstDayBoundsTests(SimpleTestCase):
    """`queries.jst_day_utc_bounds()` —— JST 日 [00:00,24:00) 換做 UTC ISO 範圍。"""

    def test_一般日子(self):
        self.assertEqual(
            queries.jst_day_utc_bounds('2026-08-14'),
            ('2026-08-13T15:00:00+00:00', '2026-08-14T15:00:00+00:00'),
        )

    def test_跨月(self):
        start, end = queries.jst_day_utc_bounds('2026-09-01')
        self.assertEqual(start, '2026-08-31T15:00:00+00:00')
        self.assertEqual(end, '2026-09-01T15:00:00+00:00')

    def test_跨年(self):
        start, _ = queries.jst_day_utc_bounds('2027-01-01')
        self.assertEqual(start, '2026-12-31T15:00:00+00:00')

    def test_閏年_2_月_29(self):
        start, _ = queries.jst_day_utc_bounds('2028-03-01')
        self.assertEqual(start, '2028-02-29T15:00:00+00:00')

    def test_範圍剛好_24_小時且首尾相接(self):
        # 連續兩日嘅 end / start 一定要一樣，否則 /details 會漏 row 或者重覆計。
        _, end_a = queries.jst_day_utc_bounds('2026-08-14')
        start_b, _ = queries.jst_day_utc_bounds('2026-08-15')
        self.assertEqual(end_a, start_b)

    def test_壞日子會_raise(self):
        for bad in ('2026-13-01', 'not-a-date', ''):
            with self.assertRaises(ValueError):
                queries.jst_day_utc_bounds(bad)


class FmtTsTests(SimpleTestCase):
    """`queries.fmt_ts()` —— UTC ISO → JST 顯示字串。"""

    def test_冇值回一劃(self):
        self.assertEqual(queries.fmt_ts(None), '-')
        self.assertEqual(queries.fmt_ts(''), '-')

    def test_UTC_轉_JST_加_9_個鐘(self):
        self.assertEqual(
            queries.fmt_ts('2026-08-13T20:15:25+00:00'),
            '2026-08-14 05:15:25 JST',
        )

    def test_已經係_JST_嘅_offset_唔會再加(self):
        self.assertEqual(
            queries.fmt_ts('2026-08-14T05:15:25+09:00'),
            '2026-08-14 05:15:25 JST',
        )

    def test_壞字串會_raise(self):
        # 同 web.views._fmt_jst 特登唔同：嗰邊會吞低錯誤回原值，呢邊唔會。
        # 邊個 caller 用邊個要清楚，所以將呢個差異釘死。
        with self.assertRaises(ValueError):
            queries.fmt_ts('唔係時間')


class AllowedSortsTests(SimpleTestCase):
    """`queries.ALLOWED_SORTS` —— 直接插落 ORDER BY，係防 SQL injection 嘅命門。"""

    def test_有_last_seen_做_fallback(self):
        # query_rows() 行 ALLOWED_SORTS.get(key, ALLOWED_SORTS['last_seen'])，
        # 冇咗呢個 key 就會 KeyError，任何未知 sort 參數都會 500。
        self.assertIn('last_seen', queries.ALLOWED_SORTS)

    def test_每個值都係安全嘅_ORDER_BY_片段(self):
        import re
        safe = re.compile(r'^[A-Za-z_]+ (ASC|DESC)(, [A-Za-z_]+ (ASC|DESC))*$')
        for key, frag in queries.ALLOWED_SORTS.items():
            self.assertRegex(frag, safe, msg=f'{key} 個 ORDER BY 片段唔安全: {frag!r}')


class WorkerTimeoutScanTests(SimpleTestCase):
    """`healthcheck_alert._scan_worker_timeouts()` —— 掃 gunicorn error log。"""

    TIMEOUT_LINE = '[2026-08-13 11:07:54 +0900] [883] [CRITICAL] WORKER TIMEOUT (pid:1025)\n'
    SIGKILL_LINE = ('[2026-08-13 11:07:59 +0900] [883] [ERROR] '
                    'Worker (pid:1025) was sent SIGKILL! Perhaps out of memory?\n')

    def setUp(self):
        self.tmpdir = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmpdir.cleanup)
        self.log = Path(self.tmpdir.name) / 'django-error.log'
        self.log.write_text(self.TIMEOUT_LINE)
        patcher = mock.patch.object(healthcheck_alert, 'ERROR_LOG', self.log)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_第一次跑唔會就住歷史狂嗌(self):
        # 冇 offset = 未監察過。個 log 有兩個月歷史，一嗌就係幾十個 push。
        n, pids, offset = healthcheck_alert._scan_worker_timeouts({})
        self.assertEqual((n, pids), (0, []))
        self.assertEqual(offset, self.log.stat().st_size)

    def test_冇新增就唔嗌(self):
        state = {'error_log_offset': self.log.stat().st_size}
        self.assertEqual(healthcheck_alert._scan_worker_timeouts(state)[:2], (0, []))

    def test_只數_WORKER_TIMEOUT_唔數_SIGKILL(self):
        # 2026-06-13 嗰批 SIGKILL 冇 WORKER TIMEOUT 前置，係 macOS _scproxy
        # fork-safety，已經由 web plist 兩個 env 修好。數埋就會捉錯已修好嘅舊問題。
        state = {'error_log_offset': self.log.stat().st_size}
        with self.log.open('a') as f:
            f.write(self.TIMEOUT_LINE.replace('1025', '1024'))
            f.write(self.SIGKILL_LINE)
        n, pids, _ = healthcheck_alert._scan_worker_timeouts(state)
        self.assertEqual((n, pids), (1, ['1024']))

    def test_log_被清空唔會爆(self):
        state = {'error_log_offset': 999999}
        self.log.write_text('')
        n, pids, offset = healthcheck_alert._scan_worker_timeouts(state)
        self.assertEqual((n, pids, offset), (0, [], 0))

    def test_log_唔存在唔會爆(self):
        with mock.patch.object(healthcheck_alert, 'ERROR_LOG', Path('/nope/missing.log')):
            self.assertEqual(
                healthcheck_alert._scan_worker_timeouts({'error_log_offset': 5}),
                (0, [], 5),
            )


class BootTimeTests(SimpleTestCase):
    """`queries._BOOT_AT` —— /about 同 /health 嘅 uptime 由佢計。"""

    def test_係_timezone_aware_UTC(self):
        # naive datetime 減 aware datetime 會 TypeError，令 /about 500。
        self.assertIsNotNone(queries._BOOT_AT.tzinfo)
        self.assertEqual(queries._BOOT_AT.utcoffset(), timezone.utc.utcoffset(None))
        self.assertLessEqual(queries._BOOT_AT, datetime.now(timezone.utc))


class MilitaryClassifierTests(SimpleTestCase):
    """`tracking.services.military` —— 四個地方（/details filter、地圖 marker、
    /stats 榜、push 規則）共用嘅**美軍**判定，錯咗會四邊一齊錯。

    留意呢個判定只認美軍。非美軍嘅軍機（本 DB 就有荷蘭 480c46、澳洲 7cfa93）
    唔會被認到，所以下面啲斷言只可以講「唔會當成美軍」，唔可以講「係民航」。"""

    def test_美軍區段邊界(self):
        from tracking.services.military import military_tag
        # 區段係 ADF7C8–AFFFFF，兩邊邊界都要 inclusive，外面一格都唔可以中
        self.assertEqual(military_tag('adf7c8'), 'US')
        self.assertEqual(military_tag('afffff'), 'US')
        self.assertIsNone(military_tag('adf7c7'))
        self.assertIsNone(military_tag('b00000'))

    def test_大細楷同前後空格都認得(self):
        from tracking.services.military import military_tag
        self.assertEqual(military_tag('AE5C94'), 'US')
        self.assertEqual(military_tag(' ae5c94 '), 'US')

    def test_壞輸入唔可以拋錯(self):
        # 呢個 function 行喺 ingest push 熱路徑同每個 map marker 上面，
        # 一拋錯就會拖冧成條 pipeline。
        from tracking.services.military import is_military, military_tag
        for bad in (None, '', '   ', 'zzz', 'ae5c94zz', 123456, object()):
            self.assertIsNone(military_tag(bad), msg=f'{bad!r} 應該回 None')
            self.assertFalse(is_military(bad))

    def test_美軍區段以外唔會被當成美軍(self):
        # 特登唔叫「民航唔會誤中」：呢啲樣本入面日本段（840000-87ffff）
        # 本身就有自衛隊機，斷言佢哋「係民航」會講錯嘢。
        # 呢個判定只保證一件事——唔喺美軍區段就唔會被標做美軍。
        from tracking.services.military import is_military
        non_us = (
            '780cb0',   # 香港民航
            '86dd90',   # 日本民航
            '4ca123',   # 愛爾蘭民航
            '840000', '87ffff',   # 日本段兩端（自衛隊同民航混住）
            '480c46',   # 荷蘭空軍——係軍機，但唔係美軍
            '7cfa93',   # 澳洲空軍——同上
        )
        for hexid in non_us:
            self.assertFalse(is_military(hexid), msg=f'{hexid} 唔應該被標做美軍')

    def test_SQL_條件由同一個區段表生成(self):
        # SQL 側同 Python 側一定要同一真源，否則 /details filter 會同地圖對唔上
        from tracking.services.military import MILITARY_HEX_RANGES, sql_military_condition
        cond = sql_military_condition('icao')
        for lo, hi in MILITARY_HEX_RANGES.values():
            self.assertIn(str(lo), cond)
            self.assertIn(str(hi), cond)
        self.assertIn('CONV(icao,16,10)', cond)


class PushLabelTests(SimpleTestCase):
    """`src/push_rules.push_label()` —— push message 嘅識別字。

    呢個 helper 專門守一個會拖冧 ingest 嘅 bug：軍機成日唔廣播 callsign
    （實測美軍 3,560 條記錄有 1,767 條 flight 係 NULL），而 ingest.py 明確會
    將空 callsign 設成 None。舊 code 直接 `flight.strip()` → AttributeError，
    一開 military push 規則就會每個 cycle 都炸。
    """

    @staticmethod
    def _push_label():
        import sys
        from pathlib import Path
        src = str(Path(__file__).resolve().parent.parent / 'src')
        if src not in sys.path:
            sys.path.insert(0, src)
        from push_rules import push_label
        return push_label

    def test_有_callsign_就用_callsign(self):
        push_label = self._push_label()
        self.assertEqual(push_label('TREK997', 'ae5c94'), 'TREK997')
        self.assertEqual(push_label('  HKE625 ', '780cb0'), 'HKE625')

    def test_冇_callsign_回_hex_大楷(self):
        # None 係真實情況（ingest.py 明確設 None），唔係假想 edge case
        push_label = self._push_label()
        for empty in (None, '', '   '):
            self.assertEqual(push_label(empty, 'ae5c94'), 'AE5C94',
                             msg=f'callsign={empty!r} 應該 fallback 去 hex')

    def test_兩樣都冇都唔可以拋錯(self):
        push_label = self._push_label()
        self.assertEqual(push_label(None, None), '')
        self.assertEqual(push_label('', ''), '')


def _src_module(name):
    """import `src/` 入面嘅舊 stdlib module（同 PushLabelTests 一樣加 sys.path）。"""
    import importlib
    import sys
    src = str(Path(__file__).resolve().parent.parent / 'src')
    if src not in sys.path:
        sys.path.insert(0, src)
    return importlib.import_module(name)


class RawArchiveTests(SimpleTestCase):
    """`src/raw_archive.py`：raw 每日存檔同 prune 保護。

    最緊要守住一樣嘢：未存檔嘅 raw 唔可以俾 `prune_raw.py` 刪走。
    """

    def setUp(self):
        self.ra = _src_module('raw_archive')

    @staticmethod
    def _utc(*args):
        return datetime(*args, tzinfo=timezone.utc)

    def test_日子未過寬限期唔匯出(self):
        from datetime import date
        oldest = '2026-12-09T05:00:00.123456+00:00'
        early = self._utc(2026, 12, 12, 0, 9)
        self.assertEqual(self.ra.days_to_export(oldest, set(), early),
                         [date(2026, 12, 9), date(2026, 12, 10)])
        late = self._utc(2026, 12, 12, 0, 10)
        self.assertEqual(self.ra.days_to_export(oldest, set(), late)[-1], date(2026, 12, 11))

    def test_有檔嘅日子跳過_最舊半截日照樣匯出(self):
        from datetime import date
        oldest = '2026-12-09T05:00:00.123456+00:00'
        now = self._utc(2026, 12, 12, 3, 0)
        self.assertEqual(self.ra.days_to_export(oldest, {date(2026, 12, 10)}, now),
                         [date(2026, 12, 9), date(2026, 12, 11)])

    def test_冇_raw_就乜都唔做(self):
        now = self._utc(2026, 12, 12, 3, 0)
        retention = self._utc(2026, 11, 12, 3, 0)
        self.assertEqual(self.ra.days_to_export(None, set(), now), [])
        self.assertEqual(self.ra.prune_cutoff(retention, None, set(), now), (retention, None))

    def test_全部存咗檔就照保留期刪(self):
        from datetime import date, timedelta
        now = self._utc(2026, 12, 12, 3, 0)
        retention = now - timedelta(days=30)
        oldest = '2026-11-12T01:00:00.000001+00:00'
        archived = {date(2026, 11, 12) + timedelta(days=i) for i in range(30)}  # 11-12 至 12-11
        cutoff, floor = self.ra.prune_cutoff(retention, oldest, archived, now)
        self.assertEqual(cutoff, retention)
        self.assertEqual(floor, self._utc(2026, 12, 12))

    def test_未存檔嘅日子唔會俾_prune_刪(self):
        from datetime import date, timedelta
        now = self._utc(2026, 12, 12, 3, 0)
        retention = now - timedelta(days=30)
        oldest = '2026-11-11T20:00:00.000001+00:00'
        # 最舊嗰日未存檔：cutoff 停喺嗰日 00:00，一行都唔刪
        archived = {date(2026, 11, 12) + timedelta(days=i) for i in range(30)}
        cutoff, _ = self.ra.prune_cutoff(retention, oldest, archived, now)
        self.assertEqual(cutoff, self._utc(2026, 11, 11))
        self.assertLess(cutoff.isoformat(), oldest)
        # 中間漏咗 11-12：就算保留期叫刪到今日，cutoff 都唔可以越過 11-12 00:00
        archived = {date(2026, 11, 11)} | {date(2026, 11, 13) + timedelta(days=i) for i in range(29)}
        cutoff, floor = self.ra.prune_cutoff(now, oldest, archived, now)
        self.assertEqual(floor, self._utc(2026, 11, 12))
        self.assertEqual(cutoff, floor)

    def test_日界一定帶微秒_同_seen_at_同一個形狀(self):
        # utf8mb4_unicode_ci 將 `.` 排喺 `+` 前面：冇微秒嘅界線會令每日第一秒嘅 row 跌落前一日
        from datetime import date
        lo, hi = self.ra.day_bounds(date(2026, 11, 12))
        self.assertEqual(lo, '2026-11-12T00:00:00.000000+00:00')
        self.assertEqual(hi, '2026-11-13T00:00:00.000000+00:00')
        self.assertEqual(len(lo), len('2026-11-12T00:00:00.348311+00:00'))
        jst = timezone(timedelta(hours=9))
        self.assertEqual(self.ra.iso_bound(datetime(2026, 11, 12, 9, 0, tzinfo=jst)), lo)

    @staticmethod
    def _row(i, raw='{"hex": "abc123", "gs": 429.9, "note": "日本"}'):
        return (i, f'2026-12-01T00:00:0{i}.000001+00:00', 'rx', 'src', 'abc123', 'TST123 ', None,
                38000.0, None, 429.9, 234.28, 12.3, 123.4, raw)

    def test_行數唔啱唔會留低檔(self):
        from datetime import date
        with tempfile.TemporaryDirectory() as d:
            rows = [self._row(i) for i in range(3)]
            with self.assertRaises(RuntimeError):
                self.ra.write_day_file(date(2026, 12, 1), iter(rows), expected=4, archive_dir=d)
            self.assertEqual(list(Path(d).iterdir()), [])

    def test_存檔讀得返原本內容_唔覆寫舊檔(self):
        import gzip
        import json
        from datetime import date
        day = date(2026, 12, 1)
        rows = [self._row(0), self._row(1, raw='not json')]
        with tempfile.TemporaryDirectory() as d:
            self.assertEqual(self.ra.write_day_file(day, rows, expected=2, archive_dir=d), 2)
            with gzip.open(self.ra.archive_path(day, d), 'rt', encoding='utf-8') as f:
                recs = [json.loads(line) for line in f]
            self.assertEqual(recs[0]['raw_json'], {'hex': 'abc123', 'gs': 429.9, 'note': '日本'})
            self.assertEqual(recs[0]['alt_baro'], 38000.0)
            self.assertIsNone(recs[0]['category'])
            self.assertEqual(recs[1]['raw_json'], 'not json')  # 壞 JSON 照原字串留低
            self.assertEqual(self.ra.archived_days(d), {day})
            with self.assertRaises(FileExistsError):
                self.ra.write_day_file(day, rows, archive_dir=d)

    def test_備份_SQL_拆返原本嘅值(self):
        import json
        from pymysql.converters import escape_item
        raw = json.dumps({'hex': 'abc123', 'note': "a,b) (c\\d 'q' \"dq\"\n日本", 'gs': 429.9},
                         ensure_ascii=False)
        values = (1001, '2026-10-03T11:24:51.741436+00:00', 'rx', 'src', 'abc123', 'TST123 ',
                  None, 38000.0, None, -1.5, 234.28, 12.345678, 123.456789, raw)
        cols = self.ra.COLUMNS
        # 用 PyMySQL 自己嘅 escape 砌 INSERT，同 12 月 1 日備份嘅寫法一樣（float 會變 38000.0e0）
        line = ('INSERT INTO sightings_raw (' + ','.join(f'`{c}`' for c in cols) + ') VALUES ('
                + ','.join(escape_item(v, 'utf8mb4') for v in values) + ');\n')
        self.assertIn('38000.0e0', line)
        got_cols, got = self.ra.parse_dump_line(line)
        self.assertEqual(got_cols, cols)
        self.assertEqual(tuple(got), values)

    def test_唔啱格式嘅_SQL_唔會靜靜雞拆錯(self):
        self.assertIsNone(self.ra.parse_dump_line('CREATE TABLE `sightings_raw` (\n'))
        with self.assertRaises(ValueError):
            self.ra.parse_sql_values("1,'a'),(2,'b'")  # 多行 VALUES
        with self.assertRaises(ValueError):
            self.ra.parse_sql_values("1 'a'")


class PipelineOrderTests(SimpleTestCase):
    def test_存檔一定行喺_prune_之前(self):
        from tracking.management.commands import ingest_pipeline
        names = [step[0] for step in ingest_pipeline.PIPELINE]
        self.assertLess(names.index('archive_raw.py'), names.index('prune_raw.py'))
