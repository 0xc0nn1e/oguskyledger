"""tracking 純函數 test —— 全部 `SimpleTestCase`，唔掂 DB。

**點解一定要 SimpleTestCase**：`SimpleTestCase.databases` 係空 set，而 Django 個
`DiscoverRunner.get_databases(suite)` 只會 setup 個 suite 真正用到嘅 alias。全部係
SimpleTestCase 嘅話，`manage.py test` **完全唔會 create test database** —— 呢部機
跑緊 live MySQL，亦唔想 `plane_history` user 要有 CREATE 權限。
跑嘅時候 output 應該見到 `Skipping setup of unused database(s)`。

一改成 `TestCase` 就會即刻試 create `test_plane_history`，唔好改。
"""

import gzip
import json
import os
import signal
import subprocess
import sys
import tempfile
import threading
from datetime import date, datetime, timedelta, timezone
from io import BytesIO, StringIO
from pathlib import Path
from unittest import mock

from django.conf import settings
from django.test import SimpleTestCase

from tracking.management.commands import healthcheck_alert
from tracking.services import maintenance, queries, stats_cache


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

    def test_JSON_讀到但凍結咗係_stale(self):
        import time
        frozen = json.dumps({'now': time.time() - 9 * 3600, 'aircraft': []}).encode()
        with self.settings(PLANE_HISTORY={'source': {'aircraft_json_url': 'http://receiver.test'}}), \
                mock.patch('urllib.request.urlopen', return_value=BytesIO(frozen)):
            status, detail = healthcheck_alert._probe_tar1090()
        self.assertEqual(status, 'stale')
        self.assertIn('過期', detail)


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
        # 帶 6 位微秒：utf8mb4_unicode_ci 將 . 排喺 + 前面，冇微秒嘅話每日第一秒嘅 row 會跌出去
        self.assertEqual(
            queries.jst_day_utc_bounds('2026-08-14'),
            ('2026-08-13T15:00:00.000000+00:00', '2026-08-14T15:00:00.000000+00:00'),
        )

    def test_跨月(self):
        start, end = queries.jst_day_utc_bounds('2026-09-01')
        self.assertEqual(start, '2026-08-31T15:00:00.000000+00:00')
        self.assertEqual(end, '2026-09-01T15:00:00.000000+00:00')

    def test_跨年(self):
        start, _ = queries.jst_day_utc_bounds('2027-01-01')
        self.assertEqual(start, '2026-12-31T15:00:00.000000+00:00')

    def test_閏年_2_月_29(self):
        start, _ = queries.jst_day_utc_bounds('2028-03-01')
        self.assertEqual(start, '2028-02-29T15:00:00.000000+00:00')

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


class CoveragePrivacyTests(SimpleTestCase):
    """公開版覆蓋圖唔可以用接收機真座標計（原因睇 queries.query_coverage）。"""

    RX = {'lat': 12.3412345, 'lon': 45.6787654}   # 亂作嘅座標（唔係日本）

    def _run(self, public):
        cursor = mock.MagicMock()
        cursor.description = [('bucket',), ('max_km',), ('cnt',), ('since',)]
        cursor.fetchall.return_value = [(0, 301.44, 12, '2026-11-25T00:00:01.000000+00:00'),
                                        (4, 120.06, 3, '2026-11-24T10:00:00.000000+00:00')]
        connection = mock.MagicMock()
        connection.cursor.return_value.__enter__.return_value = cursor
        with self.settings(PLANE_HISTORY={'receiver': self.RX}), \
                mock.patch.object(queries, 'connection', connection):
            result = queries.query_coverage(public=public)
        return result, cursor.execute.call_args.args[1]

    def test_公開版嘅_SQL_完全冇真座標(self):
        result, params = self._run(public=True)
        for secret in self.RX.values():
            self.assertNotIn(secret, params)
        # 圓心化整到 0.05° 格
        self.assertAlmostEqual(params[0], 45.70)   # lon
        self.assertAlmostEqual(params[1], 12.35)   # lat
        self.assertEqual([params[i] for i in (3, 4)], [params[0]] * 2)
        self.assertEqual([params[i] for i in (2, 5)], [params[1]] * 2)
        self.assertTrue(result['approx'])
        self.assertEqual((result['buckets'][0], result['buckets'][4], result['max']), (301.0, 120.0, 301.0))

    def test_登入版用真座標_保留小數(self):
        result, params = self._run(public=False)
        self.assertEqual((params[0], params[1]), (self.RX['lon'], self.RX['lat']))
        self.assertFalse(result['approx'])
        self.assertEqual((result['buckets'][0], result['max']), (301.4, 301.4))

    def test_cache_入面公開版喺_stats_真座標版喺外面(self):
        from tracking.services import stats_cache
        with tempfile.TemporaryDirectory() as d, \
                mock.patch.object(stats_cache, 'CACHE_PATH', Path(d) / 'stats-cache.json'), \
                mock.patch.dict(stats_cache._MEMORY_CACHE, {'mtime_ns': None, 'snapshot': None}), \
                mock.patch.object(queries, 'query_stats', return_value={'hourly': []}), \
                mock.patch.object(queries, 'query_discover', return_value={}), \
                mock.patch.object(queries, 'query_coverage',
                                  side_effect=lambda public=False: {'approx': public}) as coverage:
            stats_cache.refresh_stats_cache()
            stats, _ = stats_cache.get_stats_section('stats')
            self.assertEqual(stats['coverage'], {'approx': True})
            self.assertEqual(stats_cache.get_exact_coverage(), {'approx': False})
            self.assertNotIn('coverage_exact', stats)
            self.assertEqual(coverage.call_count, 2)

    def test_live_出錯唔交出_exception_原文(self):
        with mock.patch.object(queries, '_SOURCE_URL', 'http://receiver.test/secret-path'), \
                mock.patch.dict(queries._LIVE_CACHE, {'at': 0.0, 'data': None}), \
                mock.patch.object(queries.urllib.request, 'urlopen',
                                  side_effect=OSError('cannot reach http://receiver.test/secret-path')):
            result = queries.query_live()
        self.assertEqual(result['error'], 'receiver_unavailable')
        self.assertNotIn('receiver.test', json.dumps(result))


class PhotoCacheTests(SimpleTestCase):
    """planespotters 查唔到（timeout / 出錯）唔好當「冇相」記足一日。"""

    def setUp(self):
        queries._PHOTO_CACHE.clear()
        self.addCleanup(queries._PHOTO_CACHE.clear)

    def test_出錯只記十分鐘_查到先記一日(self):
        with mock.patch.object(queries.urllib.request, 'urlopen', side_effect=TimeoutError), \
                mock.patch.object(queries.time, 'time', return_value=1000.0):
            self.assertIsNone(queries.query_aircraft_photo('86ec12'))
        self.assertEqual(queries._PHOTO_CACHE['86ec12'], (None, 1000.0 + queries._PHOTO_FAIL_TTL))
        self.assertLess(queries._PHOTO_FAIL_TTL, 3600)

        body = BytesIO(json.dumps({'photos': [{'thumbnail_large': {'src': 'https://example.com/a.jpg'},
                                               'link': 'https://example.com/p', 'photographer': 'X'}]}).encode())
        fake = mock.MagicMock()
        fake.__enter__.return_value = body
        # 十分鐘內：用 cache，唔再打出去；過咗就再試，今次查到
        with mock.patch.object(queries.urllib.request, 'urlopen', return_value=fake) as urlopen:
            with mock.patch.object(queries.time, 'time', return_value=1000.0 + 599):
                self.assertIsNone(queries.query_aircraft_photo('86ec12'))
            self.assertEqual(urlopen.call_count, 0)
            with mock.patch.object(queries.time, 'time', return_value=1000.0 + 601):
                photo = queries.query_aircraft_photo('86ec12')
            self.assertEqual(urlopen.call_count, 1)
        self.assertEqual(photo['src'], 'https://example.com/a.jpg')
        self.assertEqual(queries._PHOTO_CACHE['86ec12'][1], 1000.0 + 601 + queries._PHOTO_TTL)


class VrsCloneTests(SimpleTestCase):
    def test_舊_clone_都會補返新加嘅_sparse_path(self):
        from tracking.services import route_import
        for needed in ('routes/schema-01', 'airports/schema-01', 'aircraft/schema-01', 'airlines/schema-01'):
            self.assertIn(needed, route_import.SPARSE_PATHS)
        with tempfile.TemporaryDirectory() as d:
            target = Path(d) / 'clone'
            (target / '.git').mkdir(parents=True)      # 當已經有 clone
            with mock.patch.object(route_import, '_git') as git:
                route_import.fetch(target)
        calls = [c.args[0] for c in git.call_args_list]
        self.assertEqual(calls, ['fetch', 'reset', 'sparse-checkout'])
        self.assertEqual(git.call_args_list[-1].args[:2] + git.call_args_list[-1].args[2:],
                         ('sparse-checkout', 'set', *route_import.SPARSE_PATHS))


class HeliCoolingTests(SimpleTestCase):
    def test_送到先起_cooldown_送唔到只係隔一陣再試(self):
        from tracking.management.commands.ingest_pipeline import heli_cooling
        now = datetime(2026, 12, 24, 3, 0, tzinfo=timezone.utc)

        def ago(minutes):
            return (now - timedelta(minutes=minutes)).isoformat()

        self.assertTrue(heli_cooling(ago(29), None, now, 30))
        self.assertFalse(heli_cooling(ago(31), None, now, 30))
        self.assertTrue(heli_cooling(None, ago(4), now, 30))    # 啱啱送唔到：隔 5 分鐘先再試
        self.assertFalse(heli_cooling(None, ago(6), now, 30))   # 以前失敗都當數，要等足 30 分鐘
        self.assertFalse(heli_cooling(ago(40), ago(6), now, 30))
        self.assertTrue(heli_cooling(ago(10), ago(40), now, 30))
        self.assertFalse(heli_cooling('壞格式', None, now, 30))
        self.assertFalse(heli_cooling(None, None, now, 30))


class LogRotationTests(SimpleTestCase):
    """`maintenance.rotate_logs()` —— 兩階段 rotation：今日改名，下一次先壓縮。"""

    def _run(self, directory, **kwargs):
        kwargs.setdefault('threshold', 100)
        kwargs.setdefault('keep', 3)
        return maintenance.rotate_logs(directory, **kwargs)

    def test_超過門檻先改名_下一次先壓縮(self):
        with tempfile.TemporaryDirectory() as d:
            d = Path(d)
            (d / 'big.log').write_bytes(b'x' * 200)
            (d / 'small.err').write_bytes(b'y' * 10)
            (d / 'stats-cache.json').write_bytes(b'z' * 500)
            first = self._run(d)
            self.assertEqual(first['rotated'], ['big.log'])
            self.assertEqual(first['compressed'], [])
            self.assertEqual((d / 'big.log.1').read_bytes(), b'x' * 200)
            self.assertFalse((d / 'big.log').exists())
            self.assertTrue((d / 'small.err').exists())
            self.assertTrue((d / 'stats-cache.json').exists())

            (d / 'big.log').write_bytes(b'new')   # 下一次 job 起身開咗新檔
            second = self._run(d)
            self.assertEqual(second['compressed'], ['big.log'])
            self.assertEqual(second['rotated'], [])
            self.assertFalse((d / 'big.log.1').exists())
            with gzip.open(d / 'big.log.1.gz') as f:
                self.assertEqual(f.read(), b'x' * 200)
            self.assertEqual((d / 'big.log').read_bytes(), b'new')
            self.assertEqual([p.name for p in d.iterdir() if p.name.startswith('.')], [])

    def test_最多留_keep_代而且新嘅係_1(self):
        with tempfile.TemporaryDirectory() as d:
            d = Path(d)
            for gen in range(5):
                (d / 'job.err').write_bytes(bytes([65 + gen]) * 200)
                self._run(d)
            self._run(d)   # 壓埋最後嗰個 .1
            names = sorted(p.name for p in d.iterdir())
            self.assertEqual(names, ['job.err.1.gz', 'job.err.2.gz', 'job.err.3.gz'])
            with gzip.open(d / 'job.err.1.gz') as f:
                self.assertEqual(f.read(1), b'E')
            with gzip.open(d / 'job.err.3.gz') as f:
                self.assertEqual(f.read(1), b'C')

    def test_搵唔到_gunicorn_pid_就唔郁_access_同_error_log(self):
        with tempfile.TemporaryDirectory() as d:
            d = Path(d)
            (d / 'django-access.log').write_bytes(b'a' * 200)
            with mock.patch.object(maintenance.os, 'kill') as kill:
                result = self._run(d, web_pid=None)
            self.assertEqual(result['skipped'], ['django-access.log'])
            self.assertTrue((d / 'django-access.log').exists())
            kill.assert_not_called()

    def test_gunicorn_log_改名之後叫佢重開(self):
        with tempfile.TemporaryDirectory() as d:
            d = Path(d)
            (d / 'django-error.log').write_bytes(b'e' * 200)
            (d / 'django-ingest.log').write_bytes(b'i' * 200)
            with mock.patch.object(maintenance.os, 'kill') as kill:
                result = self._run(d, web_pid=4321)
            kill.assert_called_once_with(4321, signal.SIGUSR1)
            self.assertTrue(result['reopened_web'])
            self.assertEqual(result['rotated'], ['django-error.log', 'django-ingest.log'])


class BackupTests(SimpleTestCase):
    """`maintenance.run_backup()` —— 密碼唔入 argv、唔完整唔留檔、目錄唔見唔自動建立。"""

    SECRET = 'not-the-real-password'

    def _plane_history(self, directory, keep=14):
        return {
            'mysql': {'user': 'plane_history', 'password': self.SECRET, 'database': 'plane_history'},
            'backup': {'dir': str(directory), 'container': 'mysql', 'keep': keep},
        }

    def _popen(self, output, rc=0, calls=None):
        def popen(cmd, env, stdout, stderr):
            if calls is not None:
                calls.append((cmd, env))
            proc = mock.Mock()
            proc.stdout = BytesIO(output)
            proc.wait.return_value = rc
            return proc
        return popen

    GOOD_DUMP = b'CREATE TABLE t (id int);\nINSERT INTO t VALUES (1);\n-- Dump completed on 2026-12-12\n'
    NOW = datetime(2026, 12, 12, 4, 30, tzinfo=timezone.utc)

    def test_未設定目錄就跳過(self):
        result = maintenance.run_backup({'mysql': {}, 'backup': {'dir': ''}})
        self.assertIn('skipped', result)

    def test_目錄唔存在就失敗而且唔會自動建立(self):
        with tempfile.TemporaryDirectory() as d:
            missing = Path(d) / 'not-mounted'
            with self.assertRaises(maintenance.BackupError):
                maintenance.run_backup(self._plane_history(missing), popen=self._popen(self.GOOD_DUMP))
            self.assertFalse(missing.exists())

    def test_密碼唔入_argv_經環境變數帶入_container(self):
        calls = []
        with tempfile.TemporaryDirectory() as d, tempfile.TemporaryDirectory() as raw:
            result = maintenance.run_backup(self._plane_history(d), now=self.NOW,
                                            popen=self._popen(self.GOOD_DUMP, calls=calls),
                                            raw_archive_dir=raw)
            cmd, env = calls[0]
            self.assertFalse(any(self.SECRET in part for part in cmd))
            self.assertEqual(env['MYSQL_PWD'], self.SECRET)
            self.assertEqual(cmd[1:5], ['exec', '-e', 'MYSQL_PWD', 'mysql'])
            self.assertIn('--ignore-table=plane_history.sightings_raw', cmd)
            self.assertEqual(result['file'], 'plane_history-20261212T043000Z.sql.gz')
            backup = Path(d) / result['file']
            with gzip.open(backup) as f:
                self.assertEqual(f.read(), self.GOOD_DUMP)
            self.assertEqual(backup.stat().st_mode & 0o777, 0o600)

    def test_輸出唔完整或者_rc_非零都唔會留低檔案(self):
        for output, rc in ((b'CREATE TABLE t (id int);\n', 0), (self.GOOD_DUMP, 2)):
            with self.subTest(rc=rc), tempfile.TemporaryDirectory() as d:
                with self.assertRaises(maintenance.BackupError):
                    maintenance.run_backup(self._plane_history(d), now=self.NOW,
                                           popen=self._popen(output, rc), raw_archive_dir=d)
                self.assertEqual(list(Path(d).iterdir()), [])

    def test_只留最新_keep_份而且唔掂其他檔(self):
        with tempfile.TemporaryDirectory() as d, tempfile.TemporaryDirectory() as raw:
            d = Path(d)
            for stamp in ('20261201T043000Z', '20261202T043000Z', '20261203T043000Z'):
                (d / f'plane_history-{stamp}.sql.gz').write_bytes(b'old')
            (d / 'notes.txt').write_text('keep me')
            result = maintenance.run_backup(self._plane_history(d, keep=2), now=self.NOW,
                                            popen=self._popen(self.GOOD_DUMP), raw_archive_dir=raw)
            self.assertEqual(result['removed'], ['plane_history-20261201T043000Z.sql.gz',
                                                 'plane_history-20261202T043000Z.sql.gz'])
            self.assertEqual(sorted(p.name for p in d.iterdir() if p.is_file()),
                             ['notes.txt', 'plane_history-20261203T043000Z.sql.gz',
                              'plane_history-20261212T043000Z.sql.gz'])

    def test_raw_存檔抄過去_已有就跳過(self):
        with tempfile.TemporaryDirectory() as d, tempfile.TemporaryDirectory() as raw:
            raw = Path(raw)
            (raw / 'sightings-2026-12-10.jsonl.gz').write_bytes(b'day10')
            (raw / 'sightings-2026-12-11.jsonl.gz').write_bytes(b'day11')
            first = maintenance.run_backup(self._plane_history(d), now=self.NOW,
                                           popen=self._popen(self.GOOD_DUMP), raw_archive_dir=raw)
            self.assertEqual(first['raw_archive_copied'], 2)
            self.assertEqual((Path(d) / 'raw-archive' / 'sightings-2026-12-11.jsonl.gz').read_bytes(),
                             b'day11')
            again = maintenance.run_backup(self._plane_history(d), now=self.NOW.replace(hour=5),
                                           popen=self._popen(self.GOOD_DUMP), raw_archive_dir=raw)
            self.assertEqual(again['raw_archive_copied'], 0)


class DailyMaintenanceCommandTests(SimpleTestCase):
    def test_未設定備份唔當失敗_備份失敗就回非零(self):
        from django.core.management import call_command
        from django.core.management.base import CommandError

        out = StringIO()
        with self.settings(PLANE_HISTORY={'mysql': {}, 'backup': {'dir': ''}}):
            call_command('daily_maintenance', '--only', 'backup', stdout=out)
        self.assertEqual(json.loads(out.getvalue())['event'], 'backup_skipped')

        with tempfile.TemporaryDirectory() as d, self.settings(PLANE_HISTORY={
                'mysql': {}, 'backup': {'dir': str(Path(d) / 'not-mounted'), 'container': 'mysql'}}):
            with self.assertRaises(CommandError):
                call_command('daily_maintenance', '--only', 'backup', stdout=StringIO())


class BackupAlertTests(SimpleTestCase):
    """`healthcheck_alert` 嘅備份 check：backup.dir 有設定先查，同一單事故 24 小時先再 push。"""

    NOW = datetime(2026, 12, 13, 12, 0, tzinfo=timezone.utc).timestamp()

    def _backup_dir(self, directory):
        return self.settings(PLANE_HISTORY={'backup': {'dir': str(directory)}})

    def test_未設定就唔查(self):
        with self.settings(PLANE_HISTORY={}):
            self.assertIsNone(healthcheck_alert._backup_problem(self.NOW))

    def test_目錄唔見_未有備份_太舊都算問題(self):
        with tempfile.TemporaryDirectory() as d:
            d = Path(d)
            with self._backup_dir(d / 'not-mounted'):
                self.assertIn('唔見', healthcheck_alert._backup_problem(self.NOW))
            with self._backup_dir(d):
                self.assertIn('未有備份', healthcheck_alert._backup_problem(self.NOW))
                (d / 'plane_history-20261212T043000Z.sql.gz').write_bytes(b'x')   # 31.5 小時前
                self.assertIsNone(healthcheck_alert._backup_problem(self.NOW))
                self.assertIn('38 小時前', healthcheck_alert._backup_problem(self.NOW + 6.5 * 3600))

    def test_目錄冇回應唔會拖死_healthcheck(self):
        release = threading.Event()

        def hang(target):
            release.wait(5)
            return []

        with tempfile.TemporaryDirectory() as d, self._backup_dir(d), \
                mock.patch.object(healthcheck_alert, 'BACKUP_PROBE_SECONDS', 0.05), \
                mock.patch.object(maintenance, 'backup_files', side_effect=hang):
            problem = healthcheck_alert._backup_problem(self.NOW)
        release.set()
        self.assertIn('冇回應', problem)

    def test_同一單事故_dedup_送唔到下次再試_好返就清(self):
        command = healthcheck_alert.Command(stdout=StringIO())
        state = {}
        with mock.patch.object(healthcheck_alert, '_send', return_value=None) as send:
            command._flag_alert(state, 'backup', '備份太舊', self.NOW, 24)
        send.assert_called_once()
        self.assertEqual(state, {})                       # 送唔到：唔記低，下個 cycle 再試
        with mock.patch.object(healthcheck_alert, '_send', return_value=200) as send:
            command._flag_alert(state, 'backup', '備份太舊', self.NOW, 24)
            command._flag_alert(state, 'backup', '備份太舊', self.NOW + 3600, 24)
            self.assertEqual(send.call_count, 1)          # 一個鐘後：dedup
            command._flag_alert(state, 'backup', '備份太舊', self.NOW + 25 * 3600, 24)
            self.assertEqual(send.call_count, 2)          # 過咗 24 小時：再提一次
            command._flag_alert(state, 'backup', None, self.NOW + 26 * 3600, 24)
            self.assertEqual(state, {})
            command._flag_alert(state, 'backup', '備份目錄唔見咗', self.NOW + 27 * 3600, 24)
            self.assertEqual(send.call_count, 3)          # 好返之後再出事 = 新事故，即刻 push
        self.assertEqual(send.call_args.args, ('ALERT · 備份目錄唔見咗',))


class ArchiveAlertTests(SimpleTestCase):
    """`healthcheck_alert` 嘅 raw 存檔 check：未存檔超過 1 日先報。"""

    NOW = datetime(2026, 12, 12, 5, 0, tzinfo=timezone.utc)
    OLDEST = '2026-11-12T05:00:00.123456+00:00'

    def _archived(self, *missing):
        days = {date(2026, 11, 12) + timedelta(days=i) for i in range(30)}   # 11-12 至 12-11
        return days - {date.fromisoformat(d) for d in missing}

    def test_齊晒或者只係尋日未出都唔報(self):
        # UTC 00:10 後尋日先會出檔，所以落後 1 日係正常
        self.assertIsNone(healthcheck_alert._archive_problem(self.OLDEST, self._archived(), self.NOW))
        self.assertIsNone(healthcheck_alert._archive_problem(
            self.OLDEST, self._archived('2026-12-11'), self.NOW))
        self.assertIsNone(healthcheck_alert._archive_problem(None, set(), self.NOW))   # 冇 raw

    def test_落後兩日就報_講埋最舊嗰日(self):
        problem = healthcheck_alert._archive_problem(
            self.OLDEST, self._archived('2026-12-10', '2026-12-11'), self.NOW)
        self.assertIn('落後 2 日', problem)
        self.assertIn('2026-12-10', problem)

    def test_DB_讀唔到唔重複報(self):
        from django.db import OperationalError
        with mock.patch.object(healthcheck_alert.raw_archive, 'oldest_seen_at',
                               side_effect=OperationalError('down')):
            self.assertIsNone(healthcheck_alert._archive_check(self.NOW))


class HealthBlindSpotTests(SimpleTestCase):
    """`healthcheck_alert` 補返嘅盲點：統計 cache、磁碟、backfill、部機以外嘅備份、網站 log。"""

    NOW = datetime(2026, 12, 24, 4, 0, tzinfo=timezone.utc)

    def test_啱啱返嚟嗰轉唔查過期(self):
        state, t = {}, 1_000_000.0
        self.assertTrue(healthcheck_alert._just_resumed(state, t))                    # 第一次行
        self.assertFalse(healthcheck_alert._just_resumed(state, t + 900))             # 下一轉開始查
        self.assertFalse(healthcheck_alert._just_resumed(state, t + 1800))
        self.assertTrue(healthcheck_alert._just_resumed(state, t + 1800 + 4 * 3600))  # 部機熄咗 4 個鐘
        self.assertFalse(healthcheck_alert._just_resumed(state, t + 2700 + 4 * 3600))

    def test_統計_cache_唔見_壞咗_版本唔啱_太舊(self):
        problem = healthcheck_alert._stats_cache_problem
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / 'stats-cache.json'
            self.assertIn('唔見咗', problem(path, self.NOW))

            def write(age_hours, version=stats_cache.CACHE_VERSION):
                path.write_text(json.dumps({
                    'version': version, 'generated_at': (self.NOW - timedelta(hours=age_hours)).isoformat()}))

            write(0.5)
            self.assertIsNone(problem(path, self.NOW))
            write(2.9)
            self.assertIsNone(problem(path, self.NOW))          # 漏一次未算
            write(4.2)
            self.assertIn('4 小時冇更新', problem(path, self.NOW))
            write(0.1, version=stats_cache.CACHE_VERSION - 1)
            self.assertIn('版本唔啱', problem(path, self.NOW))    # 新舊 code 唔夾：/api/stats 503
            path.write_text('{"version": ')
            self.assertIn('讀唔到', problem(path, self.NOW))
            path.write_text('{"version": 4}')
            self.assertIn('讀唔到', problem(path, self.NOW))      # 冇 generated_at

    def test_磁碟空間(self):
        self.assertIsNone(healthcheck_alert._disk_problem(20e9, 20, '磁碟'))
        self.assertEqual(healthcheck_alert._disk_problem(19.04e9, 20, '磁碟'), '磁碟剩返 19.0 GB（少過 20 GB）')
        self.assertIsNone(healthcheck_alert._disk_problem(None, 20, '磁碟'))     # 量唔到唔好亂嗌

    def test_MySQL_container_磁碟_量唔到回_None(self):
        cfg = {'container': 'mysql-1', 'docker_bin': '/usr/local/bin/docker'}
        df = ('Filesystem     1024-blocks     Used Available Capacity Mounted on\n'
              '/dev/vda1         65399128 26214400  39184728      41% /var/lib/mysql\n')
        run = mock.Mock(return_value=mock.Mock(returncode=0, stdout=df))
        self.assertEqual(healthcheck_alert._mysql_disk_free(cfg, run=run), 39184728 * 1024)
        self.assertEqual(run.call_args.args[0],
                         ['/usr/local/bin/docker', 'exec', 'mysql-1', 'df', '-Pk', '/var/lib/mysql'])
        self.assertEqual(run.call_args.kwargs['timeout'], healthcheck_alert.DOCKER_PROBE_SECONDS)
        for broken in (mock.Mock(return_value=mock.Mock(returncode=1, stdout='')),
                       mock.Mock(return_value=mock.Mock(returncode=0, stdout='garbage')),
                       mock.Mock(side_effect=healthcheck_alert.subprocess.TimeoutExpired('docker', 10)),
                       mock.Mock(side_effect=FileNotFoundError('docker'))):
            self.assertIsNone(healthcheck_alert._mysql_disk_free(cfg, run=broken))
        unset = mock.Mock()
        self.assertIsNone(healthcheck_alert._mysql_disk_free({'container': '', 'docker_bin': 'docker'}, run=unset))
        unset.assert_not_called()

    def _done(self, minutes_ago, **fields):
        return json.dumps({'event': 'done', 'checked': 0, 'updated': 0, 'errors': 0, **fields,
                           'at': (self.NOW - timedelta(minutes=minutes_ago)).isoformat()})

    def test_backfill_行唔完或者連續查詢失敗先報(self):
        problem = healthcheck_alert._backfill_problem
        self.assertIsNone(problem([], self.NOW))                                   # log 啱啱 rotate
        self.assertIsNone(problem(['唔係 JSON', '{"event": "start"}'], self.NOW))
        self.assertIsNone(problem([self._done(9), self._done(6), self._done(3)], self.NOW))
        self.assertIn('41 分鐘冇一轉行得完', problem([self._done(44), self._done(41)], self.NOW))
        # 有嘢查但全部失敗：三轉先報；中間有一轉成功就唔報；冇嘢要查嗰啲轉唔計
        failed = [self._done(m, checked=4, errors=4) for m in (12, 9, 6)]
        self.assertIsNone(problem(failed[:2] + [self._done(3)], self.NOW))
        self.assertIn('最近 3 轉全部查詢失敗', problem(failed + [self._done(3)], self.NOW))
        self.assertIsNone(problem(failed + [self._done(3, checked=2, updated=1, errors=1)], self.NOW))
        old = [self._done(m, checked=4, errors=4) for m in (300, 290, 280)]
        self.assertIsNone(problem(old + [self._done(3)], self.NOW))                # 兩個鐘之前嘅唔計

    def test_log_尾段讀法(self):
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / 'x.log'
            self.assertEqual(healthcheck_alert._tail_lines(path, 100), [])
            path.write_text('第一行\n第二行\n第三行\n', encoding='utf-8')
            self.assertEqual(healthcheck_alert._tail_lines(path, 1000), ['第一行', '第二行', '第三行'])
            # 由中間切入：斷開咗嗰行唔要
            self.assertEqual(healthcheck_alert._tail_lines(path, 14), ['第三行'])

    def test_部機以外嘅備份_睇成功標記(self):
        now_t = self.NOW.timestamp()
        with tempfile.TemporaryDirectory() as d:
            marker = Path(d) / 'nas-backup.prom'
            cfg = {'dir': '', 'external_marker': str(marker), 'external_max_age_hours': 30}
            self.assertIn('搵唔到成功標記 nas-backup.prom', healthcheck_alert._external_backup_problem(cfg, now_t))
            # Prometheus textfile：信入面個時間，唔係檔案修改時間
            marker.write_text(f'nas_backup_last_success_timestamp_seconds {int(now_t - 23 * 3600)}\n')
            self.assertIsNone(healthcheck_alert._external_backup_problem(cfg, now_t))
            marker.write_text(f'# HELP x\nnas_backup_last_success_timestamp_seconds {int(now_t - 53 * 3600)}\n')
            self.assertIn('53 小時冇成功', healthcheck_alert._external_backup_problem(cfg, now_t))
            # 普通標記檔：用修改時間
            marker.write_text('ok\n')
            os.utime(marker, (now_t - 40 * 3600, now_t - 40 * 3600))
            self.assertIn('40 小時冇成功', healthcheck_alert._external_backup_problem(cfg, now_t))
            os.utime(marker, (now_t - 3600, now_t - 3600))
            self.assertIsNone(healthcheck_alert._external_backup_problem(cfg, now_t))
        self.assertIsNone(healthcheck_alert._external_backup_problem(
            {'dir': '', 'external_marker': '', 'external_max_age_hours': 30}, now_t))

    def test_兩種備份都冇設定先提(self):
        base = {'external_max_age_hours': 30}
        self.assertIn('未設定任何備份', healthcheck_alert._no_backup_problem({**base, 'dir': '', 'external_marker': ''}))
        self.assertIsNone(healthcheck_alert._no_backup_problem({**base, 'dir': '/backup', 'external_marker': ''}))
        self.assertIsNone(healthcheck_alert._no_backup_problem({**base, 'dir': '', 'external_marker': '/x.prom'}))
        cfg = maintenance.backup_settings({'backup': {'external_marker': ' /x.prom '}})
        self.assertEqual((cfg['external_marker'], cfg['external_max_age_hours']), ('/x.prom', 30.0))
        self.assertEqual(maintenance.backup_settings({})['external_marker'], '')

    APP_LINES = [
        json.dumps({'at': 'x', 'level': 'WARNING', 'logger': 'web.login_throttle', 'message': '登入錯太多次，暫時鎖住',
                    'ip': '203.0.113.5'}, ensure_ascii=False),
        json.dumps({'at': 'x', 'level': 'ERROR', 'logger': 'django.request', 'message': 'Internal Server Error: /api/today',
                    'method': 'GET', 'path': '/api/today', 'status': 500,
                    'traceback': 'Traceback (most recent call last):\n  File "x.py"\nValueError: 壞咗'}, ensure_ascii=False),
        json.dumps({'at': 'x', 'level': 'WARNING', 'logger': 'django.security', 'message': '其他警告'}, ensure_ascii=False),
        '唔係 JSON',
    ]

    def test_網站_log_分類同訊息(self):
        errors, locks = healthcheck_alert._app_log_findings(self.APP_LINES)
        self.assertEqual((len(errors), len(locks)), (1, 1))
        self.assertEqual(healthcheck_alert._app_error_message(errors),
                         '網站出咗 1 個錯誤（最新：GET /api/today · ValueError: 壞咗）· 睇 data/django-app.log')
        self.assertEqual(healthcheck_alert._login_lock_message(locks),
                         '有人撞登入密碼：1 次錯太多俾鎖（203.0.113.5）· 睇 data/django-app.log')

    def test_網站_log_由上次個位讀起_送唔到下次再試(self):
        with tempfile.TemporaryDirectory() as d:
            log = Path(d) / 'django-app.log'
            command = healthcheck_alert.Command(stdout=StringIO())
            state, t0 = {}, self.NOW.timestamp()
            with mock.patch.object(healthcheck_alert, 'APP_LOG', log), \
                    mock.patch.object(healthcheck_alert, '_send', return_value=200) as send:
                command._app_log_alerts(state, t0)
                self.assertEqual(state, {'app_log_offset': 0})        # 個檔未出現：之後第一行都要報
                send.assert_not_called()
                log.write_text('\n'.join(self.APP_LINES) + '\n', encoding='utf-8')
                command._app_log_alerts(state, t0 + 900)
                self.assertEqual(send.call_count, 2)                  # 500 一個、登入鎖定一個
                self.assertEqual(state['app_log_offset'], log.stat().st_size)
                command._app_log_alerts(state, t0 + 1800)
                self.assertEqual(send.call_count, 2)                  # 冇新行
            # 新嘅 500，但 push 送唔到：offset 唔郁，下一轉再試
            with log.open('a', encoding='utf-8') as f:
                f.write(self.APP_LINES[1] + '\n')
            before = state['app_log_offset']
            later = t0 + 2 * 3600
            with mock.patch.object(healthcheck_alert, 'APP_LOG', log), \
                    mock.patch.object(healthcheck_alert, '_send', return_value=None):
                command._app_log_alerts(state, later)
            self.assertEqual(state['app_log_offset'], before)
            with mock.patch.object(healthcheck_alert, 'APP_LOG', log), \
                    mock.patch.object(healthcheck_alert, '_send', return_value=200) as send:
                command._app_log_alerts(state, later + 900)
                send.assert_called_once()
            self.assertEqual(state['app_log_offset'], log.stat().st_size)

    def test_已有舊紀錄嘅_log_第一次只記低個位(self):
        with tempfile.TemporaryDirectory() as d:
            log = Path(d) / 'django-app.log'
            log.write_text('\n'.join(self.APP_LINES) + '\n', encoding='utf-8')
            self.assertEqual(healthcheck_alert._read_new(log, None), ([], log.stat().st_size))
            self.assertEqual(healthcheck_alert._read_new(log, 10 ** 9)[1], log.stat().st_size)   # rotate 咗：由頭讀


class FailureStampTests(SimpleTestCase):
    """launchd 嘅 stderr log 冇時間戳：manage.py 失敗嗰陣補一行。"""

    def test_指令失敗_stderr_有時間戳(self):
        r = subprocess.run([sys.executable, str(Path(settings.BASE_DIR) / 'manage.py'), 'no_such_command'],
                           capture_output=True, text=True, timeout=60)
        self.assertEqual(r.returncode, 1)
        self.assertRegex(r.stderr, r"\[20\d\d-\d\d-\d\dT\d\d:\d\d:\d\d\+00:00\] manage.py no_such_command 失敗")


class VrsRoutesTests(SimpleTestCase):
    """`src/vrs_routes.py` —— callsign 正規化、揀最近接收機嗰段、顯示名。座標全部係假。"""

    AIRPORTS = {
        'AAAA': {'iata': 'AAA', 'location': 'Alpha', 'name': 'Alpha Intl', 'lat': 0.0, 'lon': 0.0},
        'BBBB': {'iata': 'BBB', 'location': 'Beta', 'name': 'Beta Intl', 'lat': 0.0, 'lon': 10.0},
        'CCCC': {'iata': '', 'location': '', 'name': 'Gamma Field', 'lat': 10.0, 'lon': 10.0},
    }
    RX = (1.0, 5.0)   # AAAA-BBBB 中間對上 1 度：離嗰段約 111 km，離 BBBB-CCCC 約 556 km

    def setUp(self):
        self.vr = _src_module('vrs_routes')

    def test_callsign_正規化(self):
        for raw, expected in (('JAL123 ', 'JAL123'), ('ana0012', 'ANA12'), ('HKE0858', 'HKE858'),
                              ('BAW12AB', 'BAW12AB'), ('7C1101', '7C1101'), ('JAL000', 'JAL0'),
                              ('', None), (None, None), ('12345', None), ('JAL12345', None)):
            with self.subTest(raw=raw):
                self.assertEqual(self.vr.normalise_callsign(raw), expected)

    def test_航段距離_最近點喺航段外就用端點(self):
        self.assertAlmostEqual(self.vr.leg_distance_km((0, 0), (0, 10), self.RX), 111.2, delta=1)
        self.assertAlmostEqual(self.vr.leg_distance_km((0, 0), (0, 10), (0, 20)), 1111.9, delta=2)

    def test_多段航線揀最近接收機嗰段(self):
        leg = self.vr.nearest_leg(['AAAA', 'BBBB', 'CCCC'], self.AIRPORTS, self.RX)
        self.assertEqual(leg[:2], ('AAAA', 'BBBB'))
        self.assertIsNone(self.vr.nearest_leg(['AAAA', 'ZZZZ'], self.AIRPORTS, self.RX))

    def test_城市名用_FR24_寫法_冇_IATA_就用_ICAO(self):
        names = self.vr.city_names({'Alphaville (AAA)': 3, 'Alpha City (AAA)': 1, '—': 5})
        self.assertEqual(names, {'AAA': 'Alphaville'})
        self.assertEqual(self.vr.airport_label('AAAA', self.AIRPORTS, names), 'Alphaville (AAA)')
        self.assertEqual(self.vr.airport_label('BBBB', self.AIRPORTS, names), 'Beta (BBB)')
        self.assertEqual(self.vr.airport_label('CCCC', self.AIRPORTS, names), 'Gamma Field (CCCC)')
        long = {'DDDD': {'iata': 'DDD', 'location': 'X' * 100, 'name': '', 'lat': 0, 'lon': 0}}
        label = self.vr.airport_label('DDDD', long, {})
        self.assertLessEqual(len(label), self.vr.LABEL_MAX)
        self.assertTrue(label.endswith(' (DDD)'))

    def test_只留接收機附近嘅航線(self):
        routes = {'TST1': ['AAAA', 'BBBB', 'CCCC'], 'TST2': ['CCCC', 'BBBB'], 'TST3': ['AAAA', 'ZZZZ']}
        rows = self.vr.build_routes(routes, self.AIRPORTS, self.RX, {}, max_km=400)
        self.assertEqual([r['callsign'] for r in rows], ['TST1'])
        self.assertEqual((rows[0]['from_airport'], rows[0]['to_airport']), ('Alpha (AAA)', 'Beta (BBB)'))
        self.assertEqual(rows[0]['airport_codes'], 'AAAA-BBBB-CCCC')

    def test_讀_CSV_正規化_callsign_重複用第一個(self):
        with tempfile.TemporaryDirectory() as d:
            routes = Path(d, 'routes', 'schema-01', 'J')
            routes.mkdir(parents=True)
            (routes / 'JAL.csv').write_text(
                '﻿Callsign,Code,Number,AirlineCode,AirportCodes\n'
                'JAL0123,JAL,0123,JAL,AAAA-BBBB\nJAL123,JAL,123,JAL,BBBB-AAAA\nJAL9,JAL,9,JAL,AAAA\n',
                encoding='utf-8')
            airports = Path(d, 'airports', 'schema-01', 'A')
            airports.mkdir(parents=True)
            (airports / 'A.csv').write_text(
                '﻿Code,Name,ICAO,IATA,Location,CountryISO2,Latitude,Longitude,AltitudeFeet\n'
                'AAAA,Alpha Intl,AAAA,AAA,Alpha,XX,0.0,0.0,10\nBAD1,No Coords,BAD1,,,XX,,,0\n',
                encoding='utf-8')
            self.assertEqual(self.vr.load_routes(d), {'JAL123': ['AAAA', 'BBBB']})   # 單一機場嗰條唔要
            self.assertEqual(set(self.vr.load_airports(d)), {'AAAA'})


class FeedFilterTests(SimpleTestCase):
    """`src/feed_filters.py` —— ingest 寫入前嘅三條規則（凍結 feed、過期機、glitch 數值）。"""

    def setUp(self):
        self.ff = _src_module('feed_filters')

    def test_now_同本機差超過_120_秒就成輪唔寫(self):
        now = 1_765_500_000.0
        self.ff.check_feed_fresh({'now': now - 5}, now)
        self.ff.check_feed_fresh({'aircraft': []}, now)          # 冇 now：舊版 tar1090，照寫
        for payload in ({'now': now - 9 * 3600}, {'now': now + 600}, {'now': 'abc'}):
            with self.subTest(payload=payload), self.assertRaises(self.ff.StaleFeedError):
                self.ff.check_feed_fresh(payload, now)

    def test_seen_超過_60_秒唔寫入(self):
        self.assertTrue(self.ff.is_recent({'seen': 12.5}))
        self.assertTrue(self.ff.is_recent({}))
        self.assertTrue(self.ff.is_recent({'seen': 60}))
        self.assertFalse(self.ff.is_recent({'seen': 60.1}))

    def test_glitch_數值存_NULL(self):
        self.assertEqual(self.ff.clean_gs(694.1), 694.1)
        self.assertEqual(self.ff.clean_gs(0), 0)
        for bad in (1328.6, -1, None, 'ground', True):
            with self.subTest(gs=bad):
                self.assertIsNone(self.ff.clean_gs(bad))
        self.assertEqual(self.ff.clean_alt_baro(52000), 52000)
        for bad in (101500, -3000, 'ground', None):
            with self.subTest(alt=bad):
                self.assertIsNone(self.ff.clean_alt_baro(bad))


class PhantomPassRuleTests(SimpleTestCase):
    """`scripts/fix_feed_glitches.phantom_clusters()` —— 決定刪邊啲 pass，認錯就會刪咗真 pass。"""

    @staticmethod
    def _fix_module():
        import importlib.util
        path = Path(__file__).resolve().parent.parent / 'scripts' / 'fix_feed_glitches.py'
        spec = importlib.util.spec_from_file_location('fix_feed_glitches', path)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)   # 淨係 import，唔會連 DB
        return module

    @staticmethod
    def _pass(start, end):
        return {'first_seen': f'2026-05-28T{start}:00.000000+00:00',
                'last_seen': f'2026-05-28T{end}:00.000000+00:00'}

    def test_成批同時開始又同時完結先當幽靈(self):
        fix = self._fix_module()
        frozen = [self._pass('08:56', '17:56'), self._pass('08:57', '17:56'), self._pass('08:55', '17:57')]
        real = [self._pass('00:07', '03:55'), self._pass('09:36', '12:30')]
        self.assertEqual([len(g) for g in fix.phantom_clusters(frozen + real)], [3])

    def test_唔夠三個或者唔同時開始都唔當(self):
        fix = self._fix_module()
        two = [self._pass('08:56', '17:56'), self._pass('08:56', '17:56')]
        staggered = [self._pass('08:00', '17:56'), self._pass('10:30', '17:57'), self._pass('12:00', '17:58')]
        self.assertEqual(fix.phantom_clusters(two), [])
        self.assertEqual(fix.phantom_clusters(staggered), [])

    def test_單獨凍結_pass_要喺天上而且高度速度完全冇變(self):
        fix = self._fix_module()
        frozen = {'min_alt_baro': 35100.0, 'max_alt_baro': 35100.0, 'min_gs': 349.9, 'max_gs': 349.9}
        self.assertTrue(fix.frozen_copy(frozen))
        for change in ({'max_alt_baro': 35125.0},                       # 高度有變：真機
                       {'max_gs': 350.1},                               # 速度有變：真機
                       {'min_alt_baro': None, 'max_alt_baro': None},   # 冇高度（落地 / 冇報）
                       {'min_gs': 0.0, 'max_gs': 0.0}):                 # 停喺地面嘅固定發射器
            with self.subTest(change=change):
                self.assertFalse(fix.frozen_copy({**frozen, **change}))
