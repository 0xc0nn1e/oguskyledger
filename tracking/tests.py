"""tracking 純函數 test —— 全部 `SimpleTestCase`，唔掂 DB。

**點解一定要 SimpleTestCase**：`SimpleTestCase.databases` 係空 set，而 Django 個
`DiscoverRunner.get_databases(suite)` 只會 setup 個 suite 真正用到嘅 alias。全部係
SimpleTestCase 嘅話，`manage.py test` **完全唔會 create test database** —— 呢部機
跑緊 live MySQL，亦唔想 `plane_history` user 要有 CREATE 權限。
跑嘅時候 output 應該見到 `Skipping setup of unused database(s)`。

一改成 `TestCase` 就會即刻試 create `test_plane_history`，唔好改。
"""

import contextlib
import gzip
import json
import os
import re
import signal
import subprocess
import sys
import tempfile
import threading
from collections import Counter
from datetime import date, datetime, timedelta, timezone
from io import BytesIO, StringIO
from pathlib import Path
from unittest import mock

from django.conf import settings
from django.test import SimpleTestCase, override_settings

from src import country_names, gap_fill
from tracking.management.commands import healthcheck_alert
from tracking.services import country_fix, maintenance, queries, stats_cache


class PassPipelineTests(SimpleTestCase):
    def test_建立失敗會向排程報錯同保留原始資料(self):
        from django.core.management.base import CommandError

        from tracking.management.commands import ingest_pipeline

        command = ingest_pipeline.Command()
        steps = [('build_passes.py', None, 120, False), ('prune_raw.py', None, 60, True)]
        with mock.patch.object(ingest_pipeline, 'PIPELINE', steps), \
             mock.patch.object(ingest_pipeline, 'run_script', return_value=mock.Mock(returncode=1)) as run, \
             mock.patch.object(command, '_heli_cluster_push') as cluster, \
             mock.patch.object(command, '_emergency_squawk_push') as squawk, \
             mock.patch.object(command.stderr, 'write'):
            with self.assertRaises(CommandError):
                command.handle()
        run.assert_called_once_with('build_passes.py', None, timeout=120)
        cluster.assert_called_once()
        squawk.assert_called_once()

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
            from tracking.services import coverage_history
            with mock.patch.object(coverage_history, 'all_time',
                                   side_effect=lambda which, recent=None: {'which': which, 'recent': recent}):
                stats_cache.refresh_stats_cache()
            stats, _ = stats_cache.get_stats_section('stats')
            self.assertEqual(stats['coverage'], {'approx': True})
            self.assertEqual(stats_cache.get_exact_coverage(), {'approx': False})
            self.assertNotIn('coverage_exact', stats)
            self.assertEqual(coverage.call_count, 2)
            # 全歷史嗰個一樣分開：公開版喺 section 入面，真座標版喺外面；各自同返自己嗰個 30 日版取大
            self.assertEqual(stats['coverage_all'], {'which': 'public', 'recent': {'approx': True}})
            self.assertEqual(stats_cache.get_exact_coverage_all(), {'which': 'exact', 'recent': {'approx': False}})
            self.assertNotIn('coverage_all_exact', stats)
            # 未有鏡像：兩個都係 None，唔影響其餘統計
            with mock.patch.object(coverage_history, 'all_time', return_value=None):
                stats_cache.refresh_stats_cache()
            self.assertIsNone(stats_cache.get_stats_section('stats')[0]['coverage_all'])
            self.assertIsNone(stats_cache.get_exact_coverage_all())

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

    def _popen_seq(self, steps, calls=None):
        """每次叫用 steps 入面下一個 (output, rc)：第一次係主 dump，第二次係 raw tail。"""
        steps = list(steps)

        def popen(cmd, env, stdout, stderr):
            output, rc = steps.pop(0)
            return self._popen(output, rc, calls)(cmd, env, stdout, stderr)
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
                # 淨係得抄 raw 存檔用嘅空目錄：冇 dump、冇 raw tail、冇暫存檔
                self.assertEqual([p.name for p in Path(d).iterdir()], ['raw-archive'])
                self.assertEqual(list((Path(d) / 'raw-archive').iterdir()), [])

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
                              'plane_history-20261212T043000Z.raw-tail.sql.gz',
                              'plane_history-20261212T043000Z.sql.gz'])

    def test_raw_tail_跟主_dump_一齊留一齊刪(self):
        with tempfile.TemporaryDirectory() as d:
            d = Path(d)
            for stamp in ('20261201T043000Z', '20261202T043000Z', '20261203T043000Z'):
                (d / f'plane_history-{stamp}.sql.gz').write_bytes(b'old')
                (d / f'plane_history-{stamp}.raw-tail.sql.gz').write_bytes(b'tail')
            # 主 dump 已經唔喺度嘅 raw tail，同埋唔係備份檔名嘅檔
            (d / 'plane_history-20261120T043000Z.raw-tail.sql.gz').write_bytes(b'orphan')
            (d / 'plane_history-notes.raw-tail.sql.gz').write_bytes(b'not ours')
            (d / 'raw-archive').mkdir()
            removed = maintenance.prune_backups(d, 2)
            self.assertEqual(removed, ['plane_history-20261201T043000Z.sql.gz',
                                       'plane_history-20261120T043000Z.raw-tail.sql.gz',
                                       'plane_history-20261201T043000Z.raw-tail.sql.gz'])
            self.assertEqual(sorted(p.name for p in d.iterdir()), [
                'plane_history-20261202T043000Z.raw-tail.sql.gz', 'plane_history-20261202T043000Z.sql.gz',
                'plane_history-20261203T043000Z.raw-tail.sql.gz', 'plane_history-20261203T043000Z.sql.gz',
                'plane_history-notes.raw-tail.sql.gz', 'raw-archive'])
            # 再跑一次冇嘢可以刪
            self.assertEqual(maintenance.prune_backups(d, 2), [])

    def test_raw_tail_由最舊未存檔日開始(self):
        day = date(2026, 12, 12)
        archived = {day - timedelta(days=n) for n in range(1, 40)}
        floor = maintenance.tail_floor
        # 尋日為止全部存咗檔：由今日 00:00 UTC 開始，帶 6 位微秒
        self.assertEqual(floor(archived, self.NOW), '2026-12-12T00:00:00.000000+00:00')
        # 今日個檔就算喺度都唔會跳過今日（今日仲寫緊）
        self.assertEqual(floor(archived | {day}, self.NOW), '2026-12-12T00:00:00.000000+00:00')
        # 中間穿咗窿（例如等緊補缺口）：由個窿開始
        self.assertEqual(floor(archived - {date(2026, 12, 9)}, self.NOW), '2026-12-09T00:00:00.000000+00:00')
        # 乜都未存：由 31 日前開始，即係 MySQL 有嘅全部（只留 30 日）
        self.assertEqual(floor(set(), self.NOW), '2026-11-11T00:00:00.000000+00:00')
        # 31 日之前嘅窿唔理：MySQL 已經冇嗰啲 row
        self.assertEqual(floor(archived - {date(2026, 11, 10)}, self.NOW), '2026-12-12T00:00:00.000000+00:00')
        # 用 UTC 日：JST 朝早仲係 UTC 尋日
        early = datetime(2026, 12, 12, 8, 0, tzinfo=timezone(timedelta(hours=9)))
        self.assertEqual(floor(archived, early), '2026-12-11T00:00:00.000000+00:00')

    def test_raw_tail_淨係_sightings_raw_未存檔嘅_row(self):
        calls = []
        with tempfile.TemporaryDirectory() as d, tempfile.TemporaryDirectory() as raw:
            for n in range(1, 60):   # 尋日為止都存咗檔，淨係 12-10 未存（例如等緊補缺口）
                (Path(raw) / f'sightings-{date(2026, 12, 12) - timedelta(days=n)}.jsonl.gz').write_bytes(b'x')
            (Path(raw) / 'sightings-2026-12-10.jsonl.gz').unlink()
            result = maintenance.run_backup(self._plane_history(d), now=self.NOW,
                                            popen=self._popen(self.GOOD_DUMP, calls=calls),
                                            raw_archive_dir=raw)
            self.assertEqual(len(calls), 2)
            cmd, env = calls[1]
            self.assertEqual(cmd[1:5], ['exec', '-e', 'MYSQL_PWD', 'mysql'])
            self.assertEqual(cmd[-3:], ["--where=seen_at >= '2026-12-10T00:00:00.000000+00:00'",
                                        'plane_history', 'sightings_raw'])
            self.assertIn('--single-transaction', cmd)
            self.assertFalse(any(part.startswith('--ignore-table') for part in cmd))
            self.assertFalse(any(self.SECRET in part for part in cmd))
            self.assertEqual(env['MYSQL_PWD'], self.SECRET)
            self.assertEqual(result['raw_tail'], 'plane_history-20261212T043000Z.raw-tail.sql.gz')
            self.assertEqual(result['raw_tail_from'], '2026-12-10T00:00:00.000000+00:00')
            tail = Path(d) / result['raw_tail']
            self.assertEqual(result['raw_tail_bytes'], tail.stat().st_size)
            self.assertEqual(tail.stat().st_mode & 0o777, 0o600)
            # healthcheck 數備份淨係數主 dump
            self.assertEqual([p.name for p in maintenance.backup_files(d)], [result['file']])

    def test_dump_失敗照樣抄_raw_存檔(self):
        with tempfile.TemporaryDirectory() as d, tempfile.TemporaryDirectory() as raw:
            (Path(raw) / 'sightings-2026-12-11.jsonl.gz').write_bytes(b'day11')
            calls = []
            with self.assertRaises(maintenance.BackupError) as caught:
                maintenance.run_backup(self._plane_history(d), now=self.NOW,
                                       popen=self._popen(self.GOOD_DUMP, rc=2, calls=calls),
                                       raw_archive_dir=raw)
            self.assertIn('DB dump 失敗', str(caught.exception))
            self.assertEqual(caught.exception.result, {'raw_archive_copied': 1})
            self.assertEqual((Path(d) / 'raw-archive' / 'sightings-2026-12-11.jsonl.gz').read_bytes(), b'day11')
            # 冇主 dump 就唔出 raw tail，亦唔會刪舊備份
            self.assertEqual(len(calls), 1)
            self.assertEqual([p.name for p in Path(d).iterdir()], ['raw-archive'])

    def test_raw_tail_失敗主_dump_照留(self):
        with tempfile.TemporaryDirectory() as d, tempfile.TemporaryDirectory() as raw:
            with self.assertRaises(maintenance.BackupError) as caught:
                maintenance.run_backup(self._plane_history(d), now=self.NOW, raw_archive_dir=raw,
                                       popen=self._popen_seq([(self.GOOD_DUMP, 0), (b'CREATE TABLE', 0)]))
            self.assertIn('raw tail 失敗', str(caught.exception))
            self.assertNotIn('DB dump 失敗', str(caught.exception))
            result = caught.exception.result
            self.assertEqual(result['file'], 'plane_history-20261212T043000Z.sql.gz')
            self.assertNotIn('raw_tail', result)
            self.assertEqual(sorted(p.name for p in Path(d).iterdir()),
                             ['plane_history-20261212T043000Z.sql.gz', 'raw-archive'])

    def test_抄_raw_存檔失敗照樣做_dump(self):
        with tempfile.TemporaryDirectory() as d, tempfile.TemporaryDirectory() as raw, \
                mock.patch.object(maintenance, 'sync_raw_archive', side_effect=OSError('disk full')):
            with self.assertRaises(maintenance.BackupError) as caught:
                maintenance.run_backup(self._plane_history(d), now=self.NOW, raw_archive_dir=raw,
                                       popen=self._popen(self.GOOD_DUMP))
            self.assertIn('抄 raw 存檔失敗：disk full', str(caught.exception))
            self.assertEqual(sorted(p.name for p in Path(d).iterdir()),
                             ['plane_history-20261212T043000Z.raw-tail.sql.gz',
                              'plane_history-20261212T043000Z.sql.gz'])
            self.assertNotIn('raw_archive_copied', caught.exception.result)

    def test_未設定_container_照樣抄_raw_存檔(self):
        with tempfile.TemporaryDirectory() as d, tempfile.TemporaryDirectory() as raw:
            (Path(raw) / 'sightings-2026-12-11.jsonl.gz').write_bytes(b'day11')
            config = self._plane_history(d)
            config['backup']['container'] = ''
            with self.assertRaises(maintenance.BackupError) as caught:
                maintenance.run_backup(config, now=self.NOW, raw_archive_dir=raw,
                                       popen=self._popen(self.GOOD_DUMP))
            self.assertEqual(str(caught.exception), 'backup.container 未設定')
            self.assertEqual(caught.exception.result, {'raw_archive_copied': 1})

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

    def test_備份失敗都記低做成咗嘅部分(self):
        from django.core.management import call_command
        from django.core.management.base import CommandError

        out = StringIO()
        error = maintenance.BackupError('DB dump 失敗：rc=2')
        error.result = {'raw_archive_copied': 3}
        with mock.patch.object(maintenance, 'run_backup', side_effect=error):
            with self.assertRaises(CommandError):
                call_command('daily_maintenance', '--only', 'backup', stdout=out)
        event = json.loads(out.getvalue())
        self.assertEqual((event['event'], event['error'], event['raw_archive_copied']),
                         ('backup_failed', 'DB dump 失敗：rc=2', 3))
        # 冇 .result 嘅 BackupError（例如備份目錄唔見咗）一樣得
        out = StringIO()
        with mock.patch.object(maintenance, 'run_backup', side_effect=maintenance.BackupError('目錄唔見咗')):
            with self.assertRaises(CommandError):
                call_command('daily_maintenance', '--only', 'backup', stdout=out)
        self.assertEqual(json.loads(out.getvalue())['error'], '目錄唔見咗')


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


def _chunk(*snapshots):
    """假 chunk 檔：gzip 咗嘅 {"files": [{now, aircraft}, …]}，aircraft 係 tar1090 嘅精簡 array。"""
    return gzip.compress(json.dumps({'files': [
        {'now': now, 'messages': 1, 'aircraft': aircraft} for now, aircraft in snapshots]}).encode())


class _FakeReceiver:
    """假接收機：chunks.json + chunk 檔。地址、座標全部係假嘅。"""

    BASE = 'http://receiver.test/tar1090/chunks/'

    def __init__(self, files, listed=None):
        self.files = files
        self.listed = list(files) if listed is None else listed     # chunks.json 列出嚟嘅檔名
        self.requests = []

    def __call__(self, url):
        self.requests.append(url)
        assert url.startswith(self.BASE), url
        name = url[len(self.BASE):]
        if name == 'chunks.json':
            return json.dumps({'chunks': self.listed[-3:], 'chunks_all': self.listed}).encode()
        if name not in self.files:
            raise gap_fill.GapFillError('HTTP 404', not_found=True)
        return self.files[name]


class _FakeDb:
    """假 sightings_raw：table 入面每行 (seen_at, icao, flight, alt_baro, gs, track, lat, lon, raw_json)。"""

    def __init__(self, live=()):
        self.table = list(live)
        self.inserted, self.commits, self.closed = [], 0, 0
        self._result = []

    def __call__(self):
        return self

    def cursor(self):
        return self

    def execute(self, sql, params=None):
        if sql.startswith('SELECT 1'):
            self._result = [(1,)] if any(params[0] <= r[0] <= params[1] for r in self.table) else []
        elif sql.startswith('SELECT DISTINCT seen_at'):
            self._result = [(v,) for v in sorted({r[0] for r in self.table if params[0] <= r[0] <= params[1]})]
        elif sql.startswith('SELECT icao'):
            self._result = [r[1:8] for r in self.table if r[0] == params[0] and '"gap_fill": true' not in r[8]]
        else:
            raise AssertionError(sql)

    def fetchone(self):
        return self._result[0] if self._result else None

    def fetchall(self):
        return list(self._result)

    def executemany(self, sql, rows):
        self.inserted.extend(rows)
        self.table.extend((r[0], r[3], r[4], r[6], r[8], r[9], r[10], r[11], r[12]) for r in rows)

    def commit(self):
        self.commits += 1

    def close(self):
        self.closed += 1


class GapFillTests(SimpleTestCase):
    """`src/gap_fill.py`：由接收機嘅歷史快照補返 ingest 斷咗嗰幾分鐘。全部用假接收機、假 DB。"""

    T0 = datetime(2026, 12, 24, 3, 0, 0, tzinfo=timezone.utc)
    NOW = T0 + timedelta(seconds=3605)
    CONFIG = {
        'gap_fill': {'mode': 'fill'},
        'source': {'name': 'tar1090-test', 'aircraft_json_url': 'http://receiver.test/tar1090/data/aircraft.json'},
        'receiver': {'name': 'Test RX', 'lat': 12.34, 'lon': 45.67},
    }
    # [hex, alt, gs, track, lat, lon, seen_pos, type, flight, messages]
    PLANE_A = ['86ec12', 36000, 451.5, 271.2, 12.50, 45.90, 0.4, 'adsb_icao', 'ANA123  ', 1200]
    PLANE_B = ['~2ab3c4', 'ground', None, None, None, None, None, 'mode_s', None, 3]
    # 正常嘅 log：120 → 303 秒漏咗兩輪（要補 180、240 秒），之後每分鐘一輪
    CYCLES = (0, 61, 120, 303, *range(363, 3601, 60))

    @staticmethod
    def _fleet():
        """六架機：自我檢查要同 DB 對夠數先算數。"""
        return [[f'86ed{n:02x}', 30000 + n * 100, 400.0 + n, 90.0 + n, 12.4 + n / 100, 45.8 + n / 100, 0.5,
                 'adsb_icao', f'JAL{n:03d} ', 500 + n] for n in range(6)]

    def _name(self, sealed_s):
        return f'chunk_{int(self.T0.timestamp() + sealed_s) * 1000}.gz'      # tar1090：封口時間，毫秒

    def _receiver(self, **changes):
        base = self.T0.timestamp()
        files = {
            self._name(240): _chunk(*[(base + s, [self.PLANE_A, self.PLANE_B]) for s in range(0, 240, 8)]),
            self._name(480): _chunk(*[(base + s, [self.PLANE_A]) for s in range(240, 480, 8)]),
            self._name(3600): _chunk(*[(base + s, self._fleet()) for s in range(3360, 3600, 8)]),
            'current_large.gz': _chunk(),
            'current_small.gz': _chunk(),
        }
        files.update(changes)
        return _FakeReceiver(files)

    def _live(self, swap=False):
        """正常 ingest 寫落 DB 嘅 row：同最新嗰個 chunk 同一段時間，每分鐘一輪，數值差少少。"""
        rows = []
        for s in range(3362, 3600, 60):
            seen_at = gap_fill.iso(self.T0 + timedelta(seconds=s))
            for a in self._fleet():
                gs, track = (a[3], a[2]) if swap else (a[2], a[3])
                rows.append((seen_at, a[0], a[8].strip(), a[1] + 50.0, gs + 2, track + 1, a[4] + 0.001,
                             a[5] + 0.001, '{}'))
        return rows

    def _log(self, directory, *offsets_s, extra=()):
        lines = [json.dumps({'seen_at': (self.T0 + timedelta(seconds=s)).isoformat(), 'receiver': 'x',
                             'fetched_aircraft': 3, 'inserted_rows': 3, 'skipped_stale': 0})
                 for s in offsets_s or self.CYCLES]
        path = Path(directory) / 'django-ingest.log'
        path.write_text('\n'.join([*lines, *extra]) + '\n')
        return path

    def _run(self, directory, receiver, db=None, mode='fill', now=None, clock=None):
        printed = []
        summary = gap_fill.run(
            {**self.CONFIG, 'gap_fill': {'mode': mode}}, now=now or self.NOW, fetch=receiver, connect_db=db,
            log_path=Path(directory) / 'django-ingest.log', state_path=Path(directory) / 'state.json',
            clock=clock or (lambda: 0.0), out=lambda line, flush=False: printed.append(json.loads(line)))
        return summary, printed

    def _state(self, directory):
        return gap_fill.load_state(Path(directory) / 'state.json')

    # ---- 搵缺口

    def test_由_log_搵漏咗嘅分鐘_冇_row_嘅輪唔當缺口(self):
        with tempfile.TemporaryDirectory() as d:
            # 正常 60 秒一輪；120→303 漏咗兩輪；303→429 漏咗一輪（126 秒）；0 row 嗰輪照計係成功
            log = self._log(d, 0, 61, 120, 303, 429, 490, extra=[
                '{"enriched": 0, "at": "2026-12-24T03:01:00+00:00"}', '唔係 JSON',
                '{"seen_at": "壞", "inserted_rows": 1}',
                '{"event": "gap_fill", "at": "2026-12-24T03:20:00.000000+00:00", "rows": 5}'])
            cycles = gap_fill.read_cycles(gap_fill.tail_lines(log))
            self.assertEqual(len(cycles), 6)
            targets = gap_fill.find_targets(cycles, self.NOW)
            self.assertEqual([int((t - self.T0).total_seconds()) for t in targets], [180, 240, 363])
            # 超過 8 小時嘅唔使試：接收機都冇晒
            self.assertEqual(gap_fill.find_targets(cycles, self.NOW + timedelta(hours=8)), [])
            self.assertEqual(gap_fill.find_targets([], self.NOW), [])
            # 正常上落（實測 55–80 秒）唔當缺口
            steady = [self.T0 + timedelta(seconds=s) for s in (0, 58, 137, 199, 262)]
            self.assertEqual(gap_fill.find_targets(steady, self.NOW), [])

    def test_chunk_檔名係封口時間毫秒_揀_chunk_前後各攞多一個_檔名要乾淨(self):
        self.assertEqual(gap_fill.chunk_epoch('chunk_1000000480123.gz'), 1000000480.123)
        self.assertEqual(gap_fill.chunk_epoch('chunk_1000000480.gz'), 1000000480.0)       # 淨係得秒都得
        for name in ('current_large.gz', 'chunk_.gz', 'chunk_12ab.gz', 'chunk_1000000480123.zst'):
            self.assertIsNone(gap_fill.chunk_epoch(name))
        stamped = [f'chunk_{(1000000000 + s) * 1000}.gz' for s in (0, 480, 960, 1440)]
        names = gap_fill.chunk_names({'chunks_all': [
            *stamped, 'current_large.gz', '../etc/passwd', 'http://evil.test/x.gz', 'a/b.gz', '..', 5]})
        self.assertEqual(names, [*stamped, 'current_large.gz'])
        # 500–600 秒喺封口時間 960 嗰個 chunk 入面；前面攞多一個
        self.assertEqual(gap_fill.pick_chunks(names, 1000000500, 1000000600), [*stamped[1:3], 'current_large.gz'])
        self.assertEqual(gap_fill.pick_chunks(names, 1000000500, 1000001000), [*stamped[1:4], 'current_large.gz'])
        self.assertEqual(gap_fill.pick_chunks(names, 100, 200), [stamped[0], 'current_large.gz'])
        self.assertEqual(gap_fill.pick_chunks(names, 2000000000, 2000000060), [stamped[3], 'current_large.gz'])
        self.assertEqual(gap_fill.pick_chunks(['x.gz', 'y.gz'], 0, 1), ['x.gz', 'y.gz'])     # 冇時間：全部攞
        self.assertEqual(gap_fill.chunk_names({'chunks': ['chunk_1.gz']}), ['chunk_1.gz'])    # 冇 chunks_all
        with self.assertRaises(gap_fill.GapFillError):
            gap_fill.chunk_names(['唔係 object'])

    def test_解壓_幾個_member_同補零都得_太大就停(self):
        self.assertEqual(gap_fill.load_json(gzip.compress(b'{"files"') + gzip.compress(b': []}')), {'files': []})
        self.assertEqual(gap_fill.load_json(gzip.compress(b'{"a": 1}') + b'\0' * 32), {'a': 1})
        self.assertEqual(gap_fill.load_json(b'{"a": 2}'), {'a': 2})                  # 冇壓過都得
        with mock.patch.object(gap_fill, 'MAX_UNPACKED_BYTES', 1000):
            with self.assertRaisesRegex(gap_fill.GapFillError, '太大'):
                gap_fill.load_json(gzip.compress(b'[' + b'1,' * 5000 + b'1]'))
        for broken in (b'\x1f\x8b broken', gzip.compress(b'{"a": 1}')[:-12], gzip.compress(b'<html>'), b'\xff\xfe'):
            with self.assertRaises(gap_fill.GapFillError):
                gap_fill.load_json(broken)
        with self.assertRaisesRegex(gap_fill.GapFillError, 'files'):
            gap_fill.parse_chunk(gzip.compress(b'{"now": 1, "aircraft": []}'))
        self.assertEqual(gap_fill.parse_chunk(_chunk((30.0, ['x']), (10, []), ('壞', []), (20.5, None))),
                         [(10.0, []), (30.0, ['x'])])

    def test_快照入面一架機變_row_規則同_ingest_一樣(self):
        seen_at = '2026-12-24T03:00:08.000000+00:00'
        row = gap_fill.make_row(seen_at, gap_fill.aircraft_fields(self.PLANE_A), 'Test RX', 'tar1090-test')
        self.assertEqual(row[:6], (seen_at, 'Test RX', 'tar1090-test', '86ec12', 'ANA123', None))
        self.assertEqual(row[6:12], (36000, None, 451.5, 271.2, 12.50, 45.90))
        raw = json.loads(row[12])
        self.assertEqual((raw['gap_fill'], raw['flight'], raw['messages'], raw['type']), (True, 'ANA123  ', 1200, 'adsb_icao'))
        self.assertNotIn('gap_fill_age', raw)
        ground = gap_fill.make_row(seen_at, gap_fill.aircraft_fields(self.PLANE_B), 'r', 's', age=16.04)
        self.assertEqual(ground[3:12], ('~2ab3c4', None, None, None, None, None, None, None, None))
        self.assertEqual(json.loads(ground[12]), {'hex': '~2ab3c4', 'alt_baro': 'ground', 'type': 'mode_s',
                                                  'messages': 3, 'gap_fill': True, 'gap_fill_age': 16.0})
        glitch = gap_fill.make_row(seen_at, gap_fill.aircraft_fields(['abc123', 101500, 1328, 90, 12.4, 45.7]), 'r', 's')
        self.assertEqual(glitch[6:10], (None, None, None, 90))               # glitch 高度 / 速度存 NULL
        self.assertEqual(json.loads(glitch[12])['alt_baro'], 101500)         # raw_json 照存原值
        # 冇精簡過嘅快照（dict）都得；太耐冇訊息嘅唔寫
        full = gap_fill.make_row(seen_at, {'hex': 'DEF456 ', 'flight': 'JAL1', 'category': 'A3', 'alt_geom': 5100}, 'r', 's')
        self.assertEqual((full[3], full[4], full[5], full[7]), ('def456', 'JAL1', 'A3', 5100))
        self.assertIsNone(gap_fill.make_row(seen_at, {'hex': 'old001', 'seen': 500}, 'r', 's'))
        self.assertIsNone(gap_fill.make_row(seen_at, {'flight': 'NOHEX'}, 'r', 's'))
        self.assertIsNone(gap_fill.aircraft_fields(['short', 1]))
        self.assertIsNone(gap_fill.aircraft_fields('junk'))

    def test_一個目標夾埋之前_55_秒嘅快照_每架機攞最新嗰次(self):
        base = self.T0.timestamp()
        moved = [*self.PLANE_A[:4], 12.60, 46.00, *self.PLANE_A[6:]]
        plane_c = ['86ec99', 5000, 180, 10, 12.3, 45.6, 1, 'adsb_icao', 'ADO55', 40]
        snapshots = [
            (base + 60, [plane_c, self.PLANE_B]),       # 太舊：120 - 60 = 60 秒前，唔用
            (base + 68, [self.PLANE_A, self.PLANE_B]),
            (base + 100, [moved]),
            (base + 116, [plane_c]),
            (base + 124, [self.PLANE_B]),               # 目標之後：唔用
        ]
        target = gap_fill.Target(self.T0 + timedelta(seconds=120))
        later = gap_fill.Target(self.T0 + timedelta(seconds=180))
        gap_fill.feed_targets([target, later], snapshots, (12.34, 45.67))
        self.assertTrue(target.usable)
        self.assertEqual((target.used, target.bad, target.anchor), (3, 0, base + 116))
        rows = {r[3]: r for r in target.rows('Test RX', 'tar1090-test')}
        self.assertEqual(sorted(rows), ['86ec12', '86ec99', '~2ab3c4'])
        self.assertEqual({r[0] for r in rows.values()}, {'2026-12-24T03:01:56.000000+00:00'})
        self.assertEqual(rows['86ec12'][10:12], (12.60, 46.00))                      # 攞最新嗰次嘅位置
        self.assertEqual(json.loads(rows['86ec12'][12])['gap_fill_age'], 16.0)
        self.assertEqual(json.loads(rows['~2ab3c4'][12])['gap_fill_age'], 48.0)
        self.assertNotIn('gap_fill_age', json.loads(rows['86ec99'][12]))
        # 下一個目標（180 秒）淨係得 124 秒嗰個快照：最新嘅都係 56 秒前 → 超出視窗，唔用
        self.assertEqual((later.used, later.usable), (0, False))
        stale = gap_fill.Target(self.T0 + timedelta(seconds=160))
        gap_fill.feed_targets([stale], snapshots)
        self.assertEqual((stale.used, stale.anchor, stale.usable), (2, base + 124, False))    # 最新嗰個係 36 秒前

    def test_欄位對錯位就唔收(self):
        rx = (12.34, 45.67)
        self.assertTrue(gap_fill.fields_plausible([self.PLANE_A, self.PLANE_B], rx))
        self.assertTrue(gap_fill.fields_plausible([], rx))
        swapped = ['86ec12', 36000, 451.5, 271.2, 45.90, 12.50, 0.4, 'adsb_icao', 'ANA123', 1]   # 經緯度對調
        self.assertFalse(gap_fill.fields_plausible([swapped], rx))           # 離接收機幾千 km
        self.assertTrue(gap_fill.fields_plausible([swapped], None))          # 冇接收機座標：淨係查範圍 / 類型
        shifted = ['86ec12', 'ANA123', 36000, 451.5, 271.2, 12.5, 45.9]      # 多咗一格：高度嗰格變咗字
        self.assertFalse(gap_fill.fields_plausible([shifted], rx))
        for bad in (['唔係hex', 1, 2, 3, 12.5, 45.9], ['86ec12', 1, 'x', 3, 12.5, 45.9], ['86ec12', 1, 2, 3, 95, 45.9],
                    ['86ec12', 1, 2, 3, 12.5, None], ['86ec12', 1, 2, 3, 12.5, 45.9, 0, 't', 7], 'junk', ['a', 'b']):
            self.assertFalse(gap_fill.fields_plausible([self.PLANE_A, bad], rx), bad)
        target = gap_fill.Target(self.T0)
        target.add(self.T0.timestamp() - 4, [shifted], rx)
        self.assertEqual((target.bad, target.used, target.usable), (1, 0, False))

    # ---- 成個流程

    def test_補返漏咗嘅分鐘_之後唔會重複補(self):
        with tempfile.TemporaryDirectory() as d:
            self._log(d)
            receiver, db = self._receiver(), _FakeDb(self._live())
            summary, printed = self._run(d, receiver, db)
            self.assertEqual([p['event'] for p in printed], ['gap_fill_selftest', 'gap_fill'])
            test = printed[0]
            self.assertEqual((test['ok'], test['crosschecked'], test['entry_shapes']), (True, True, ['array[10]']))
            self.assertEqual(test['crosscheck'], {'compared': 24, 'flight': '24/24', 'alt_baro': '24/24',
                                                  'gs': '24/24', 'track': '24/24', 'lat': '24/24', 'lon': '24/24',
                                                  # 頭一輪之前唔夠 55 秒快照，淨係比後面三輪
                                                  'live_rows': 18, 'union_rows': 18, 'union_common': 18})
            self.assertEqual((test['chunks'], test['snapshots'], test['interval_s'], test['name_minus_last_s']),
                             (3, 30, 8.0, 8.0))
            self.assertEqual((summary['targets'], summary['filled'], summary['rows'], summary['pending']), (2, 2, 4, 0))
            self.assertNotIn('blocked', summary)
            # 目標 180 秒 → 用到 176 秒為止嘅快照；目標 240 秒 → 第二個 chunk 嘅 240 秒快照
            self.assertEqual(sorted({r[0] for r in db.inserted}), [
                '2026-12-24T03:02:56.000000+00:00', '2026-12-24T03:04:00.000000+00:00'])
            ages = {(r[0][14:19], r[3]): json.loads(r[12]).get('gap_fill_age') for r in db.inserted}
            self.assertEqual(ages, {('02:56', '86ec12'): None, ('02:56', '~2ab3c4'): None,
                                    ('04:00', '86ec12'): None, ('04:00', '~2ab3c4'): 8.0})
            self.assertEqual({r[1:3] for r in db.inserted}, {('Test RX', 'tar1090-test')})
            self.assertEqual((db.commits, db.closed), (2, 1))
            # 唔使下載成 8 個鐘：目標附近嗰兩個 chunk + 未封口嗰兩個；自我檢查讀最新嗰個
            self.assertEqual(sorted(u.rsplit('/', 1)[1] for u in receiver.requests), sorted([
                'chunks.json', self._name(3600), self._name(240), self._name(480), 'current_large.gz',
                'current_small.gz']))
            for line in printed:
                self.assertNotIn('receiver.test', json.dumps(line))
                self.assertNotIn('12.34', json.dumps(line))
            self.assertEqual(sorted(self._state(d)['done'].values()), ['filled', 'filled'])
            # 下一輪：log 入面個缺口仲喺度，但 state 記低咗 → 完全唔掂接收機
            again = self._receiver()
            self.assertIsNone(self._run(d, again, db, now=self.NOW + timedelta(seconds=60))[0])
            self.assertEqual(again.requests, [])
            # state 唔見咗（例如手動刪）：DB 入面已經有嗰分鐘嘅 raw → 唔會補多次
            (Path(d) / 'state.json').unlink()
            summary, _ = self._run(d, self._receiver(), db, now=self.NOW + timedelta(seconds=120))
            self.assertEqual((summary['existing'], summary['filled'], len(db.inserted)), (2, 0, 4))

    def test_dry_run_唔寫_DB_轉做_fill_先真係補(self):
        with tempfile.TemporaryDirectory() as d:
            self._log(d)
            db = _FakeDb(self._live())
            summary, printed = self._run(d, self._receiver(), db, mode='dry-run')
            self.assertEqual((summary['mode'], summary['filled'], summary['rows']), ('dry-run', 2, 4))
            self.assertEqual(summary['detail'], [
                {'target': '2026-12-24T03:03:00.000000+00:00', 'seen_at': '2026-12-24T03:02:56.000000+00:00',
                 'snapshots': 7, 'rows': 2, 'result': 'filled'},
                {'target': '2026-12-24T03:04:00.000000+00:00', 'seen_at': '2026-12-24T03:04:00.000000+00:00',
                 'snapshots': 7, 'rows': 2, 'result': 'filled'}])
            self.assertEqual((db.inserted, db.commits), ([], 0))
            later = self.NOW + timedelta(seconds=60)
            self.assertIsNone(self._run(d, self._receiver(), db, mode='dry-run', now=later)[0])   # 唔會每分鐘重做
            summary, _ = self._run(d, self._receiver(), db, now=later)                             # 轉做 fill
            self.assertEqual((summary['filled'], len(db.inserted)), (2, 4))

    def test_預設關_乜都唔做(self):
        with tempfile.TemporaryDirectory() as d:
            self._log(d)
            receiver = self._receiver()
            for mode in (None, 'off', '亂寫'):
                self.assertIsNone(self._run(d, receiver, _FakeDb(), mode=mode)[0])
            self.assertIsNone(gap_fill.run({}, now=self.NOW, fetch=receiver, state_path=Path(d) / 'state.json',
                                           log_path=Path(d) / 'django-ingest.log'))
            self.assertEqual(receiver.requests, [])
            self.assertFalse((Path(d) / 'state.json').exists())

    def test_已經有_raw_嘅分鐘唔補_接收機都冇嘅記低唔再試(self):
        with tempfile.TemporaryDirectory() as d:
            # 第二個缺口（1203 → 1390 秒）冇 chunk 蓋到：接收機嗰陣都冇資料
            self._log(d, 0, 61, 120, 303, *range(363, 1204, 60), *range(1390, 3601, 60))
            near = gap_fill.iso(self.T0 + timedelta(seconds=185))
            db = _FakeDb([*self._live(), (near, '86ec12', 'ANA123', 36000.0, 450.0, 270.0, 12.5, 45.9, '{}')])
            summary, _ = self._run(d, self._receiver(), db)
            self.assertEqual((summary['targets'], summary['existing'], summary['filled'], summary['missing']),
                             (4, 1, 1, 2))
            self.assertEqual({r[0] for r in db.inserted}, {'2026-12-24T03:04:00.000000+00:00'})
            state = self._state(d)
            self.assertEqual(sorted(state['done'].values()), ['existing', 'filled', 'missing', 'missing'])
            self.assertNotIn('pending_days', state)

    def test_chunk_讀唔到就成個目標留返下一輪_唔好補一半(self):
        with tempfile.TemporaryDirectory() as d:
            self._log(d)
            db = _FakeDb(self._live())
            # 兩個目標都要用第一個 chunk（240 秒嗰個目標要佢最尾幾個快照）
            summary, printed = self._run(d, self._receiver(**{self._name(240): b'\x1f\x8b broken gzip'}), db)
            self.assertEqual((summary['errors'], summary['filled'], summary['missing'], summary['pending']), (1, 0, 0, 2))
            self.assertEqual(db.inserted, [])
            state_path = Path(d) / 'state.json'
            self.assertEqual(self._state(d)['pending_days'], ['2026-12-24'])
            self.assertEqual(gap_fill.days_waiting_fill(self.NOW, state_path), {date(2026, 12, 24)})
            # state 太舊就唔再擋住 raw 存檔
            self.assertEqual(gap_fill.days_waiting_fill(self.NOW + timedelta(hours=10), state_path), set())
            # 原地踏步：同一個狀況 15 分鐘內唔再印
            summary, printed = self._run(d, self._receiver(**{self._name(240): b'\x1f\x8b broken gzip'}), db,
                                         now=self.NOW + timedelta(seconds=60))
            self.assertEqual((summary['pending'], printed), (2, []))
            # 之後讀得返：補齊，唔再擋存檔
            summary, printed = self._run(d, self._receiver(), db, now=self.NOW + timedelta(seconds=120))
            self.assertEqual((summary['filled'], summary['pending'], len(db.inserted), len(printed)), (2, 0, 4, 1))
            self.assertEqual(gap_fill.days_waiting_fill(self.NOW, state_path), set())

    def test_時間預算用晒就停手_下一輪繼續(self):
        with tempfile.TemporaryDirectory() as d:
            self._log(d)
            db = _FakeDb(self._live())
            summary, _ = self._run(d, self._receiver(), db, clock=lambda: 99.0 if db.commits else 0.0)   # 寫完第一個就超時
            self.assertEqual((summary['filled'], summary['pending']), (1, 1))
            summary, _ = self._run(d, self._receiver(), db, now=self.NOW + timedelta(seconds=60))
            self.assertEqual((summary['targets'], summary['filled'], len(db.inserted)), (1, 1, 4))

    def test_接收機已經輪走咗嘅_chunk_當冇資料_唔係錯誤(self):
        with tempfile.TemporaryDirectory() as d:
            self._log(d)
            receiver = self._receiver()
            del receiver.files[self._name(240)]          # chunks.json 仲列住，但檔案已經刪咗（404）
            db = _FakeDb(self._live())
            summary, _ = self._run(d, receiver, db)
            self.assertEqual((summary['errors'], summary['missing'], summary['filled'], summary['pending']), (0, 1, 1, 0))
            self.assertEqual([(r[0][14:19], r[3]) for r in db.inserted], [('04:00', '86ec12')])

    def test_格式變咗_fill_唔寫入_連續失敗先警報_之後慢慢試(self):
        with tempfile.TemporaryDirectory() as d:
            self._log(d)
            base = self.T0.timestamp()
            weird = ['86ec12', 'ANA123', 36000, 451.5, 271.2, 12.5, 45.9]       # 接收機升級後多咗一格
            files = {self._name(s + 240): _chunk(*[(base + t, [weird]) for t in range(s, s + 240, 8)])
                     for s in (0, 240, 3360)}
            db = _FakeDb(self._live())
            printed_all = []
            for n in range(1, gap_fill.SELFTEST_ALERT_FAILS + 3):
                receiver = _FakeReceiver(dict(files))
                summary, printed = self._run(d, receiver, db, now=self.NOW + timedelta(seconds=60 * n))
                printed_all += printed
                self.assertEqual((summary['filled'], summary['pending'], db.inserted), (0, 2, []))
                self.assertIn('自我檢查未過', summary['blocked'])
                state = self._state(d)
                fails = min(n, gap_fill.SELFTEST_ALERT_FAILS)       # 夠數之後隔 15 分鐘先再試
                self.assertEqual((state['selftest']['ok'], state['selftest']['fails']), (False, fails))
                self.assertEqual(gap_fill.selftest_problem(state) is not None, n >= gap_fill.SELFTEST_ALERT_FAILS)
                self.assertEqual(state['pending_days'], ['2026-12-24'])
            problem = gap_fill.selftest_problem(state)
            self.assertIn('格式唔啱', problem)
            self.assertNotIn('receiver.test', problem)
            # 唔會每分鐘洗版：自我檢查印第 1 次同夠數嗰次，「補唔到」印一次
            self.assertEqual([p['event'] for p in printed_all], ['gap_fill_selftest', 'gap_fill', 'gap_fill_selftest'])
            # 15 分鐘後再試；接收機修好咗就即刻補
            summary, _ = self._run(d, self._receiver(), db, now=self.NOW + timedelta(minutes=25))
            self.assertEqual((summary['filled'], self._state(d)['selftest']['ok']), (2, True))
            self.assertIsNone(gap_fill.selftest_problem(self._state(d)))

    def test_未同_DB_對過數_fill_唔寫入_對唔上就當格式錯(self):
        with tempfile.TemporaryDirectory() as d:
            self._log(d)
            # DB 冇同一段時間嘅 row：對唔到數 → 自我檢查算過，但未有憑據，fill 唔寫
            db = _FakeDb()
            summary, printed = self._run(d, self._receiver(), db)
            self.assertEqual((printed[0]['ok'], printed[0]['crosschecked'], printed[0]['crosscheck']), (True, False, None))
            self.assertEqual((summary['filled'], summary['pending'], db.inserted), (0, 2, []))
            self.assertIn('未同 DB 對過數', summary['blocked'])
            self.assertFalse(gap_fill.can_fill(self._state(d)))
            self.assertIsNone(gap_fill.selftest_problem(self._state(d)))
            # dry-run 照樣講會補乜
            self.assertEqual(self._run(d, self._receiver(), db, mode='dry-run')[0]['filled'], 2)
        with tempfile.TemporaryDirectory() as d:
            self._log(d)
            # DB 嘅速度 / 航向同快照調轉咗（即係 array 嗰兩格對錯）：經緯度睇唔出，要靠對數
            db = _FakeDb(self._live(swap=True))
            summary, printed = self._run(d, self._receiver(), db)
            self.assertEqual((printed[0]['ok'], printed[0]['crosscheck']['gs'], printed[0]['crosscheck']['lat']),
                             (False, '0/24', '24/24'))
            self.assertIn('對唔上', printed[0]['error'])
            self.assertEqual((summary['filled'], db.inserted), (0, []))

    def test_對數_數據太少唔下結論_補返嚟嘅_row_唔攞嚟對(self):
        base = self.T0.timestamp()
        snapshots = [(base + s, self._fleet()) for s in range(3360, 3600, 8)]
        full = gap_fill.crosscheck(snapshots, _FakeDb(self._live()))
        self.assertIs(gap_fill.crosscheck_verdict(full), True)
        few = gap_fill.crosscheck(snapshots, _FakeDb(self._live()[:6]))
        self.assertEqual(few['compared'], 6)
        self.assertIsNone(gap_fill.crosscheck_verdict(few))
        self.assertIsNone(gap_fill.crosscheck(snapshots, _FakeDb()))
        self.assertIsNone(gap_fill.crosscheck([], _FakeDb(self._live())))
        self.assertIsNone(gap_fill.crosscheck_verdict(None))
        # 正常 ingest 同快照差太遠（> 5 秒）嗰輪唔比
        sparse = [(base + s, self._fleet()) for s in (3392, 3452, 3512, 3572)]       # 每個都同正常嗰輪差 30 秒
        self.assertIsNone(gap_fill.crosscheck(sparse, _FakeDb(self._live())))
        filled = [(r[0], *r[1:8], '{"hex": "x", "gap_fill": true}') for r in self._live()]
        self.assertIsNone(gap_fill.crosscheck(snapshots, _FakeDb(filled)))
        # 轉彎中：航向 359 同 2 度係差 3 度，唔係 357
        self.assertTrue(gap_fill._close('track', 359.0, 2.0))
        self.assertFalse(gap_fill._close('track', 90.0, 130.0))
        self.assertTrue(gap_fill._close('flight', 'ANA123', 'ANA123 '))

    def test_冇飛機嘅夜晚_自我檢查唔下結論_唔當失敗(self):
        with tempfile.TemporaryDirectory() as d:
            self._log(d, 0, 60, 120)                      # 冇缺口
            base = self.T0.timestamp()
            empty = _FakeReceiver({self._name(s): _chunk(*[(base + t, []) for t in range(s - 240, s, 8)])
                                   for s in (3120, 3360, 3600)})
            summary, printed = self._run(d, empty, _FakeDb())
            self.assertEqual((printed[0]['ok'], summary['targets']), (None, 0))
            self.assertIn('冇飛機', printed[0]['note'])
            state = self._state(d)
            self.assertNotIn('ok', state['selftest'])
            self.assertIsNone(gap_fill.selftest_problem(state))
            # 15 分鐘內唔再試；之後再試都唔重複印同一句
            self.assertIsNone(self._run(d, empty, _FakeDb(), now=self.NOW + timedelta(minutes=5))[0])
            self.assertEqual(len(empty.requests), 4)
            _, printed = self._run(d, empty, _FakeDb(), now=self.NOW + timedelta(minutes=16))
            self.assertEqual((len(empty.requests), printed), (8, []))
            # 之前過咗嘅結論唔會俾「判斷唔到」洗走
            good = self._receiver()
            self._run(d, good, _FakeDb(self._live()), now=self.NOW + timedelta(minutes=40))
            self.assertTrue(gap_fill.can_fill(self._state(d)))
            self._run(d, empty, _FakeDb(), now=self.NOW + timedelta(days=1))
            self.assertTrue(gap_fill.can_fill(self._state(d)))

    def test_自我檢查每日一次_成功之後同一日唔再做(self):
        with tempfile.TemporaryDirectory() as d:
            self._log(d, 0, 60, 120)
            receiver, db = self._receiver(), _FakeDb(self._live())
            self._run(d, receiver, db)
            self.assertEqual(len(receiver.requests), 2)                  # chunks.json + 最新嗰個 chunk
            self.assertIsNone(self._run(d, receiver, db, now=self.NOW + timedelta(hours=5))[0])
            self.assertEqual(len(receiver.requests), 2)
            self._run(d, receiver, db, now=self.NOW + timedelta(days=1))
            self.assertEqual(len(receiver.requests), 4)

    def test_index_讀唔到_印一行_唔帶地址_缺口留返之後補(self):
        with tempfile.TemporaryDirectory() as d:
            self._log(d)

            def broken(url):
                raise gap_fill.GapFillError('HTTP 503')

            summary, printed = self._run(d, broken, _FakeDb())
            self.assertEqual([p['event'] for p in printed], ['gap_fill_selftest', 'gap_fill'])
            self.assertEqual((printed[0]['error'], printed[1]['blocked']), ('chunks.json：HTTP 503',) * 2)
            self.assertEqual((summary['pending'], self._state(d)['pending_days']), (2, ['2026-12-24']))
            self.assertNotIn('receiver.test', json.dumps(printed))
        with self.assertRaisesRegex(gap_fill.GapFillError, 'aircraft.json'):
            gap_fill.chunk_base('http://receiver.test/aircraft.json')

    def test_http_錯誤訊息唔帶地址(self):
        import urllib.error
        url = 'http://receiver.test/tar1090/chunks/chunks.json'
        cases = [(urllib.error.HTTPError(url, 404, 'Not Found', None, None), 'HTTP 404', True),
                 (urllib.error.HTTPError(url, 503, 'x', None, None), 'HTTP 503', False),
                 (urllib.error.URLError(f'no route to {url}'), 'URLError', False),
                 (TimeoutError(url), 'TimeoutError', False)]
        for error, message, not_found in cases:
            with mock.patch.object(gap_fill.urllib.request, 'urlopen', side_effect=error):
                with self.assertRaises(gap_fill.GapFillError) as caught:
                    gap_fill.http_get(url)
            self.assertEqual((str(caught.exception), caught.exception.not_found), (message, not_found))

    def test_healthcheck_嗰一行(self):
        off = gap_fill.status_line({}, gap_fill.load_state('/nonexistent/state.json'))
        self.assertEqual(off, '補缺口: 未開（config gap_fill.mode）')
        with tempfile.TemporaryDirectory() as d:
            self._log(d)
            self._run(d, self._receiver(), _FakeDb(self._live()))
            line = gap_fill.status_line({'gap_fill': {'mode': 'fill'}}, self._state(d))
            self.assertEqual(line, '補缺口: OK fill，自我檢查 OK（2026-12-24）；近 8 小時：補咗 2（每項 = 一分鐘）')
        fresh = gap_fill.status_line({'gap_fill': {'mode': 'fill'}}, gap_fill.load_state('/nonexistent/state.json'))
        self.assertIn('自我檢查未有結論，未同 DB 對過數所以暫時唔寫入；近 8 小時：冇缺口', fresh)
        failing = {'done': {}, 'selftest': {'ok': False, 'fails': 9, 'error': 'chunks.json：HTTP 404'},
                   'pending_days': ['2026-12-24']}
        line = gap_fill.status_line({'gap_fill': {'mode': 'dry-run'}}, failing)
        self.assertEqual(line, '補缺口: 警告 dry-run，自我檢查失敗 9 次：chunks.json：HTTP 404；近 8 小時：冇缺口'
                               '（每項 = 一分鐘），等緊補 1 日')

    def test_砌_chunks_路徑(self):
        self.assertEqual(gap_fill.chunk_base('http://receiver.test/tar1090/data/aircraft.json'),
                         'http://receiver.test/tar1090/chunks/')
        for bad in (None, '', 'http://receiver.test/aircraft.json'):
            with self.assertRaises(gap_fill.GapFillError):
                gap_fill.chunk_base(bad)

    def test_pipeline_次序_補缺口喺_ingest_之後_砌_pass_同存檔之前(self):
        from tracking.management.commands import ingest_pipeline
        steps = {step[0]: (i, step[3]) for i, step in enumerate(ingest_pipeline.PIPELINE)}
        self.assertEqual(steps['gap_fill.py'][0], steps['ingest.py'][0] + 1)
        self.assertLess(steps['gap_fill.py'][0], steps['build_passes.py'][0])
        self.assertLess(steps['gap_fill.py'][0], steps['archive_raw.py'][0])
        self.assertTrue(steps['gap_fill.py'][1])            # 容錯：補唔到唔可以拖冧 ingest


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
            # only：淨係留指定嘅 callsign（用正規化咗嘅寫法對）
            self.assertEqual(self.vr.load_routes(d, only={'JAL123', 'ANA1'}), {'JAL123': ['AAAA', 'BBBB']})
            self.assertEqual(self.vr.load_routes(d, only={'JAL0123'}), {})
            self.assertEqual(self.vr.load_routes(d, only=set()), {})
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


class CountryNamesTests(SimpleTestCase):
    """`src/country_names.py`：國家名一律中文，全系統得呢一個對照表。"""

    def test_以前識譯嗰十四個名照舊(self):
        old = {'Japan': '日本', 'South Korea': '韓國', 'China': '中國', 'United States': '美國',
               'Hong Kong': '香港', 'Taiwan': '台灣', 'Singapore': '新加坡', 'Canada': '加拿大',
               'Thailand': '泰國', 'Philippines': '菲律賓', 'Viet Nam': '越南',
               'United Arab Emirates': '阿聯酋', 'Luxembourg': '盧森堡', 'Malaysia': '馬來西亞'}
        for english, chinese in old.items():
            with self.subTest(name=english):
                self.assertEqual(country_names.to_zh(english), chinese)

    def test_其他_script_寫死嘅中文名都喺表入面(self):
        # enrich_operator.OPERATOR_RULES 同 backfill_reg_browser.REG_DATA 用緊嘅寫法
        for name in ('日本', '韓國', '香港', '印度', '美國', '意大利', '中國'):
            with self.subTest(name=name):
                self.assertTrue(country_names.is_known(name))
                self.assertEqual(country_names.to_zh(name), name)

    def test_舊嗰七個位址區段結果冇變(self):
        for icao, want in (('71c010', '韓國'), ('71bf34', '韓國'), ('845dee', '日本'), ('78195c', '中國'),
                           ('800abc', '印度'), ('a12345', '美國'), ('4ca123', '愛爾蘭')):
            with self.subTest(icao=icao):
                self.assertEqual(country_names.country_for_icao(icao), want)

    def test_以前係未知嘅區段而家估到(self):
        for icao, want in (('3c6444', '德國'), ('06a123', '卡塔爾'), ('899123', '台灣'),
                           ('789abc', '香港'), ('76cabc', '新加坡'), ('ABCDEF', '美國')):
            with self.subTest(icao=icao):
                self.assertEqual(country_names.country_for_icao(icao), want)

    def test_唔係_ICAO_位址或者未分配就係未知(self):
        for icao in ('~2ab3c4', '', None, 'zzzzzz', '12345', 'f00001', 123456):
            with self.subTest(icao=icao):
                self.assertEqual(country_names.country_for_icao(icao), '未知')
                self.assertIsNone(country_names.icao_iso2(icao))

    def test_對照表本身一致(self):
        cn = country_names
        sizes = [end - start for start, end, _iso in cn.ICAO_BLOCKS]
        self.assertEqual(sizes, sorted(sizes))   # 細範圍行先：香港嗰格要快過包住佢嘅中國大格
        for start, end, iso in cn.ICAO_BLOCKS:
            self.assertLessEqual(start, end)
            self.assertIn(iso, cn.COUNTRIES)
        chinese = [names[1] for names in cn.COUNTRIES.values()]
        english = [names[0].lower() for names in cn.COUNTRIES.values()]
        self.assertEqual(len(chinese), len(set(chinese)))
        self.assertEqual(len(english), len(set(english)))
        self.assertTrue(all(name and not name.isascii() for name in chinese))
        self.assertTrue(all(iso in cn.COUNTRIES for iso in cn._ALIASES.values()))
        self.assertFalse(set(cn._ALIASES) & set(english))
        self.assertTrue(all(key == key.lower() for key in list(cn._ALIASES) + list(cn._NO_COUNTRY)))

    def test_英文名唔理大細楷同空白_唔識就原樣交返(self):
        self.assertEqual(country_names.to_zh('  germany '), '德國')
        self.assertEqual(country_names.to_zh('GERMANY'), '德國')
        self.assertEqual(country_names.to_zh('Atlantis'), 'Atlantis')
        self.assertEqual(country_names.to_zh('南韓'), '南韓')
        self.assertEqual(country_names.to_zh(''), '')
        self.assertIsNone(country_names.to_zh(None))
        self.assertFalse(country_names.is_known('Germany'))
        self.assertFalse(country_names.is_known('未知'))
        self.assertTrue(country_names.is_zh('未知'))

    def test_接收機頁面嘅特別寫法(self):
        for english, chinese in (('Côte d’Ivoire', '科特迪瓦'), ('DR Congo', '剛果民主共和國'),
                                 ('Republic of the Congo', '剛果共和國'), ('Cabo Verde', '佛得角'),
                                 ('São Tomé and Príncipe', '聖多美和普林西比'),
                                 ('Micronesia, Federated States of', '密克羅尼西亞'),
                                 ('Turks and Caicos Islands', '特克斯和凱科斯群島'),
                                 ('South Sudan', '南蘇丹'), ('Timor-Leste', '東帝汶')):
            with self.subTest(name=english):
                self.assertEqual(country_names.to_zh(english), chinese)
        for nothing in ('n/a', 'N/A', 'Unassigned', 'ICAO (temporary)', 'ICAO (special use)'):
            with self.subTest(name=nothing):
                self.assertEqual(country_names.to_zh(nothing), '未知')

    def test_登記號講明嘅地區(self):
        for registration, want in (('B-LXA', '香港'), ('B-HNR', '香港'), ('B-KQA', '香港'), ('b-lxa', '香港'),
                                   ('B-MAK', '澳門'), ('VP-BXX', '百慕達'), ('VQ-BXX', '百慕達'),
                                   ('VP-CXX', '開曼群島'), ('VQ-TXX', '特克斯和凱科斯群島'),
                                   ('M-ABCD', '馬恩島'), ('2-ABCD', '根西島'), ('P4-ABC', '阿魯巴'),
                                   ('T7-ABC', '聖馬力諾'), ('JU-1234', '蒙古')):
            with self.subTest(registration=registration):
                self.assertEqual(country_names.territory_for_registration(registration), want)
        # 中國大陸（數字開頭）、台灣（五位數字）、其他國家：唔關呢啲規則事
        for registration in ('B-1234', 'B-30AB', 'B-18901', 'B-H12', 'B-LX', 'JA114A', 'N123AB',
                             'G-ABCD', 'VP-FXX', '9M-ABC', '', None):
            with self.subTest(registration=registration):
                self.assertIsNone(country_names.territory_for_registration(registration))

    def test_resolve_嘅優先次序(self):
        resolve = country_names.resolve
        # 1. 登記號講明嘅地區大過一切（以前頁面嘅 China 會同 enrich_operator 嘅「香港」掉嚟掉去）
        self.assertEqual(resolve('780a12', 'B-LXA', reported='China', existing='中國'), '香港')
        self.assertEqual(resolve('406abc', 'VP-CXX', reported='United Kingdom', existing='英國'), '開曼群島')
        # 2. 現有值：英文就譯，中文就留（頁面講第二個國家都唔郁，表冇嘅中文寫法都留）
        self.assertEqual(resolve('3c6444', 'D-AIXA', existing='Germany'), '德國')
        self.assertEqual(resolve('3c6444', 'D-AIXA', reported='France', existing='德國'), '德國')
        self.assertEqual(resolve('71c010', 'HL8010', reported='South Korea', existing='南韓'), '南韓')
        # 3. 現有值冇料（空 / 未知 / n/a）先用頁面報嘅
        self.assertEqual(resolve('5007ab', 'T7-ABC1', reported='San Marino', existing='未知'), '聖馬力諾')
        self.assertEqual(resolve('3c6444', 'D-AIXA', reported='Germany', existing=None), '德國')
        self.assertEqual(resolve('3c6444', 'D-AIXA', reported='Germany', existing=''), '德國')
        # 4. 頁面都冇先用位址區段 —— 但係要有登記先用
        self.assertEqual(resolve('86e123', 'JA86AB', reported='n/a', existing='未知'), '日本')
        self.assertEqual(resolve('a12345', 'N123AB'), '美國')
        # 冇登記就唔估：實例係日本國內線嘅機用緊烏干達區段嘅位址（transponder 設錯）
        self.assertEqual(resolve('06803b', None, reported='n/a', existing='未知'), '未知')
        self.assertEqual(resolve('06803b', '  ', existing=None), '未知')
        # 全部都冇：留返譯唔到嘅原值，再冇先係未知；永遠唔會回 None 或者 n/a
        self.assertEqual(resolve('~2ab3c4', None, reported='Atlantis'), 'Atlantis')
        self.assertEqual(resolve('~2ab3c4', None, existing='Atlantis'), 'Atlantis')
        self.assertEqual(resolve('~2ab3c4', None, reported='n/a', existing=''), '未知')
        self.assertEqual(resolve('f00001', None, reported='ICAO (temporary)'), '未知')
        self.assertEqual(resolve(None), '未知')
        # 譯唔到嘅英文舊值：有登記就用位址區段，冇就留返原值
        self.assertEqual(resolve('3c6444', 'D-AIXA', existing='Atlantis'), '德國')
        self.assertEqual(resolve('3c6444', None, existing='Atlantis'), 'Atlantis')


class _CountryCursor:
    def __init__(self, db):
        self.db = db
        self.rows = []
        self.rowcount = -1

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def execute(self, sql, params=None):
        self.db.statements.append(sql.split('(')[0].strip() if 'LOCK' in sql else sql.split()[0])
        if 'GET_LOCK' in sql:
            self.rows = [(self.db.lock,)]
        elif 'RELEASE_LOCK' in sql:
            self.rows = [(1,)]
        elif 'FROM aircraft_registry_cache' in sql:
            self.rows = sorted(self.db.registry)
        elif 'FROM aircraft_passes' in sql:
            last_id, limit = params
            self.rows = [row for row in self.db.passes if row[0] > last_id][:limit]
        else:
            raise AssertionError(f'未預計嘅 SQL：{sql}')

    def executemany(self, sql, seq):
        seq = list(seq)
        self.db.writes.append((sql, seq))
        self.rowcount = len(seq)

    def fetchall(self):
        return self.rows

    def fetchone(self):
        return self.rows[0]


class _CountryDb:
    """假 Django connection：registry [(icao, 登記, 國家)]、pass [(pass_id, icao, 國家)]。"""

    def __init__(self, registry, passes, lock=1):
        self.registry, self.passes, self.lock = registry, passes, lock
        self.statements, self.writes = [], []

    def cursor(self):
        return _CountryCursor(self)


class CountryFixTests(SimpleTestCase):
    """`manage.py normalise_countries`：執返 DB 入面嘅英文國家名。認錯就會改錯成千行。"""

    # 06803b：冇登記、位址喺烏干達區段嘅日本機（真實例子）—— registry 同 pass 都唔可以估做烏干達
    REGISTRY = [('780a12', 'B-LXA', '中國'), ('3c6444', 'D-AIXA', 'Germany'), ('86e123', 'JA86AB', '未知'),
                ('~2ab3c4', None, None), ('845dee', 'JA114A', '日本'), ('06803b', None, '未知')]
    PASSES = [(1, '3c6444', 'Germany'), (2, '780a12', '中國'), (3, '780a12', '香港'), (4, '86e123', None),
              (5, '845dee', '日本'), (6, 'abcdef', 'United States'), (7, '06803b', '未知')]

    def _run(self, db, apply, base):
        fake_transaction = mock.Mock()
        fake_transaction.atomic.side_effect = contextlib.nullcontext
        with mock.patch.object(country_fix, 'connection', db), \
             mock.patch.object(country_fix, 'transaction', fake_transaction), \
             mock.patch.object(country_fix, 'BACKFILL_CHUNK', 3), \
             override_settings(BASE_DIR=base):
            return country_fix.normalise(apply=apply)

    def test_planned_淨係喺有得改先回新值(self):
        self.assertEqual(country_fix.planned('3c6444', None, 'Germany'), '德國')
        self.assertEqual(country_fix.planned('780a12', 'B-LXA', '中國'), '香港')
        self.assertEqual(country_fix.planned('86e123', 'JA86AB', None), '日本')
        self.assertEqual(country_fix.planned('86e123', 'JA86AB', '未知'), '日本')
        self.assertIsNone(country_fix.planned('86e123', None, '未知'))          # 冇登記：唔照位址估
        self.assertIsNone(country_fix.planned('06803b', None, None))
        self.assertIsNone(country_fix.planned('845dee', 'JA114A', '日本'))     # 已經啱
        self.assertIsNone(country_fix.planned('~2ab3c4', None, None))          # 估唔到：唔好寫「未知」
        self.assertIsNone(country_fix.planned('~2ab3c4', None, 'Atlantis'))    # 譯唔到：留返原值
        self.assertIsNone(country_fix.planned('71c010', None, '南韓'))          # 表冇嘅中文寫法：唔郁

    def test_預覽淨係計_乜都唔寫(self):
        db = _CountryDb(list(self.REGISTRY), list(self.PASSES))
        with tempfile.TemporaryDirectory() as tmp:
            (Path(tmp) / 'data').mkdir()
            result = self._run(db, False, Path(tmp))
            self.assertEqual(list((Path(tmp) / 'data').iterdir()), [])
        self.assertEqual(db.writes, [])
        self.assertNotIn('SELECT GET_LOCK', db.statements)
        self.assertEqual(result['applied'], False)
        self.assertIsNone(result['backup'])
        self.assertEqual(result['registry']['scanned'], 6)
        self.assertEqual(result['registry']['to_change'], 3)
        self.assertIsNone(result['registry']['updated'])
        self.assertEqual(sorted(result['registry']['pairs']),
                         [['Germany', '德國', 1], ['中國', '香港', 1], ['未知', '日本', 1]])
        self.assertEqual(result['passes']['scanned'], 7)
        self.assertEqual(result['passes']['to_change'], 4)
        self.assertIn([None, '日本', 1], result['passes']['pairs'])
        self.assertIn(['United States', '美國', 1], result['passes']['pairs'])

    def test_apply_先記低原值再改_每批攞鎖(self):
        db = _CountryDb(list(self.REGISTRY), list(self.PASSES))
        with tempfile.TemporaryDirectory() as tmp:
            (Path(tmp) / 'data').mkdir()
            result = self._run(db, True, Path(tmp))
            backup = Path(tmp) / result['backup']
            with gzip.open(backup, 'rt', encoding='utf-8') as f:
                saved = [json.loads(line) for line in f]
        self.assertTrue(result['backup'].startswith('data/country-fix-'))
        self.assertEqual([row for row in saved if row['table'] == 'registry'],
                         [{'table': 'registry', 'icao': '3c6444', 'country': 'Germany'},
                          {'table': 'registry', 'icao': '780a12', 'country': '中國'},
                          {'table': 'registry', 'icao': '86e123', 'country': '未知'}])
        self.assertEqual([row for row in saved if row['table'] == 'pass'],
                         [{'table': 'pass', 'pass_id': 1, 'country': 'Germany'},
                          {'table': 'pass', 'pass_id': 2, 'country': '中國'},
                          {'table': 'pass', 'pass_id': 4, 'country': None},
                          {'table': 'pass', 'pass_id': 6, 'country': 'United States'}])
        registry_sql, registry_rows = db.writes[0]
        self.assertIn('country <=> %s', registry_sql)   # 淨係改仲係原值嘅行
        self.assertEqual(registry_rows, [('德國', '3c6444', 'Germany'), ('香港', '780a12', '中國'),
                                         ('日本', '86e123', '未知')])
        pass_rows = [row for sql, rows in db.writes[1:] for row in rows]
        self.assertEqual(pass_rows, [('德國', 1), ('香港', 2), ('日本', 4), ('美國', 6)])
        self.assertEqual(result['registry']['updated'], 3)
        self.assertEqual(result['passes']['updated'], 4)
        # 7 行 pass、每批 3 行：3 批有料 + 1 批空，每批都攞鎖同放鎖
        self.assertEqual(db.statements.count('SELECT GET_LOCK'), 4)
        self.assertEqual(db.statements.count('SELECT RELEASE_LOCK'), 4)

    def test_執完再行係零改動(self):
        fixed_registry = [('780a12', 'B-LXA', '香港'), ('3c6444', 'D-AIXA', '德國'), ('86e123', 'JA86AB', '日本'),
                          ('~2ab3c4', None, None), ('845dee', 'JA114A', '日本'), ('06803b', None, '未知')]
        fixed_passes = [(1, '3c6444', '德國'), (2, '780a12', '香港'), (3, '780a12', '香港'), (4, '86e123', '日本'),
                        (5, '845dee', '日本'), (6, 'abcdef', '美國'), (7, '06803b', '未知')]
        db = _CountryDb(fixed_registry, fixed_passes)
        with tempfile.TemporaryDirectory() as tmp:
            (Path(tmp) / 'data').mkdir()
            result = self._run(db, True, Path(tmp))
        self.assertEqual(db.writes, [])
        self.assertEqual(result['registry']['to_change'], 0)
        self.assertEqual(result['passes']['to_change'], 0)

    def test_攞唔到_build_passes_把鎖就停(self):
        from tracking.services.route_import import RouteImportError
        db = _CountryDb(list(self.REGISTRY), list(self.PASSES), lock=0)
        with tempfile.TemporaryDirectory() as tmp:
            (Path(tmp) / 'data').mkdir()
            with self.assertRaises(RouteImportError):
                self._run(db, True, Path(tmp))
        self.assertEqual(len(db.writes), 1)                        # registry 改咗，pass 一行都未掂
        self.assertIn('aircraft_registry_cache', db.writes[0][0])
        self.assertNotIn('SELECT RELEASE_LOCK', db.statements)     # 冇攞到就唔好放

    def test_指令預設預覽_加_apply_先寫_出錯交返非零(self):
        from django.core.management import call_command
        from django.core.management.base import CommandError

        from tracking.services.route_import import RouteImportError
        out = StringIO()
        with mock.patch.object(country_fix, 'normalise', return_value={'registry': {'pairs': [['Germany', '德國', 1]]},
                                                                      'applied': False}) as run:
            call_command('normalise_countries', stdout=out)
        run.assert_called_once_with(apply=False)
        line = json.loads(out.getvalue())
        self.assertEqual(line['event'], 'country_fix')
        self.assertIn('德國', out.getvalue())   # 中文照出，唔好變 \uXXXX
        with mock.patch.object(country_fix, 'normalise', return_value={'applied': True}) as run:
            call_command('normalise_countries', '--apply', stdout=StringIO())
        run.assert_called_once_with(apply=True)
        with mock.patch.object(country_fix, 'normalise', side_effect=RouteImportError('鎖住咗')):
            with self.assertRaises(CommandError):
                call_command('normalise_countries', stdout=StringIO())


class SqlSyntaxTests(SimpleTestCase):
    def test_冇再用_VALUES_函數(self):
        """`ON DUPLICATE KEY UPDATE col = VALUES(col)` 由 MySQL 8.0.20 起 deprecated，一律用 `AS new` 別名。"""
        root = Path(settings.BASE_DIR)
        pattern = re.compile(r'VALUES\(\s*[A-Za-z_]+\s*\)')
        bad = []
        for folder in ('src', 'scripts', 'tracking', 'enrichment', 'notifications', 'web', 'api'):
            for path in sorted((root / folder).rglob('*.py')):
                if path.name != 'tests.py' and pattern.search(path.read_text(encoding='utf-8')):
                    bad.append(str(path.relative_to(root)))
        self.assertEqual(bad, [])


class SquawkAlertTests(SimpleTestCase):
    """緊急 squawk push 嘅判斷（tracking/services/squawk_alert.py）。"""

    NOW = datetime(2026, 12, 24, 6, 0, 30, tzinfo=timezone.utc)

    def _row(self, icao, seconds_ago, squawk, flight='TREK994', alt=5700):
        seen = (self.NOW - timedelta(seconds=seconds_ago)).isoformat()
        raw = json.dumps({'hex': icao, 'squawk': squawk, 'flight': flight}, ensure_ascii=False)
        return (icao, flight, seen, alt, raw)

    def _pick(self, *rows):
        from tracking.services import squawk_alert
        return squawk_alert.pick_alerts(list(rows), self.NOW)

    def test_淨係認三個緊急_code(self):
        from tracking.services.squawk_alert import emergency_code
        for code in ('7500', '7600', '7700'):
            self.assertEqual(emergency_code(json.dumps({'squawk': code})), code)
            self.assertEqual(emergency_code({'squawk': code}), code)
        for raw in ('{"squawk": "2432"}', '{"squawk": "7000"}', '{"emergency": "general"}',
                    '{"flight": "7700"}', '壞 JSON', '[]', None, {'squawk': None}):
            self.assertIsNone(emergency_code(raw), raw)

    def test_連續兩輪同一個_code_先通知(self):
        alerts = self._pick(self._row('ae5c54', 5, '7600'), self._row('ae5c54', 66, '7600'))
        self.assertEqual(len(alerts), 1)
        self.assertEqual((alerts[0]['icao'], alerts[0]['code'], alerts[0]['flight'], alerts[0]['alt_baro']),
                         ('ae5c54', '7600', 'TREK994', 5700))
        # 單獨一行（可能係解碼錯）唔通知
        self.assertEqual(self._pick(self._row('ae5c54', 5, '7600')), [])

    def test_最新一行唔係今輪就唔通知(self):
        # 架機走咗，或者今輪 ingest 失敗：舊嗰兩行唔好再推
        self.assertEqual(self._pick(self._row('ae5c54', 80, '7600'), self._row('ae5c54', 140, '7600')), [])

    def test_code_變咗或者解除咗要重新數(self):
        self.assertEqual(self._pick(self._row('ae5c54', 5, '7700'), self._row('ae5c54', 66, '7600'),
                                    self._row('ae5c54', 126, '7600')), [])
        self.assertEqual(self._pick(self._row('ae5c54', 5, '2432'), self._row('ae5c54', 66, '7700'),
                                    self._row('ae5c54', 126, '7700')), [])

    def test_callsign_用最近有嘅嗰行_冇就_None(self):
        alerts = self._pick(self._row('ae5c54', 5, '7600', flight=None),
                            self._row('ae5c54', 66, '7600', flight='TREK994 '))
        self.assertEqual(alerts[0]['flight'], 'TREK994')
        alerts = self._pick(self._row('ae5c54', 5, '7600', flight=None),
                            self._row('ae5c54', 66, '7600', flight=None))
        self.assertIsNone(alerts[0]['flight'])

    def test_一輪有上限而且唔理壞時間(self):
        from tracking.services import squawk_alert
        rows = []
        for n in range(squawk_alert.MAX_PER_RUN + 2):
            rows += [self._row(f'84000{n}', 5, '7700'), self._row(f'84000{n}', 66, '7700')]
        rows.append(('840099', 'X', '唔係時間', None, '{"squawk": "7700"}'))
        alerts = squawk_alert.pick_alerts(rows, self.NOW)
        self.assertEqual([a['icao'] for a in alerts], ['840000', '840001', '840002'])

    def test_訊息格式(self):
        from tracking.services.squawk_alert import message
        alert = {'icao': 'ae5c54', 'flight': 'TREK994', 'code': '7600', 'alt_baro': 5700.0}
        self.assertEqual(message(alert, None, 'C30J', None),
                         '⚠ SQUAWK 7600 通訊失效 · TREK994 | AE5C54 | C30J | 5,700 ft')
        self.assertEqual(
            message({'icao': '8467a2', 'flight': 'JAL123', 'code': '7700', 'alt_baro': 'ground'},
                    'JA123A', 'B738', 'Tokyo (HND)>Fukuoka (FUK)'),
            '⚠ SQUAWK 7700 緊急情況 · JAL123 | JA123A | B738 | Tokyo (HND)>Fukuoka (FUK)')
        # 冇 callsign、冇登記：hex 只出一次
        self.assertEqual(message({'icao': 'ae5c54', 'flight': None, 'code': '7500', 'alt_baro': None}),
                         '⚠ SQUAWK 7500 劫機 · AE5C54')

    def test_查詢界線帶微秒_只粗篩三個_code(self):
        from tracking.services import squawk_alert
        now = datetime(2026, 12, 24, 6, 0, 0, tzinfo=timezone.utc)   # 微秒啱啱係 0
        with mock.patch.object(squawk_alert, 'connection') as db:
            cur = db.cursor.return_value.__enter__.return_value
            cur.fetchall.return_value = []
            self.assertEqual(squawk_alert.recent_rows(now), [])
        sql, params = cur.execute.call_args[0]
        self.assertEqual(params[0], '2026-12-24T05:56:40.000000+00:00')
        self.assertEqual(params[1:], ['%"7500"%', '%"7600"%', '%"7700"%'])
        self.assertEqual(sql.count('raw_json LIKE %s'), 3)


class SquawkPushCommandTests(SimpleTestCase):
    """ingest_pipeline 嘅緊急 squawk push 接線：開關、dedup、寫 push_log、出錯唔拖冧 pipeline。"""

    ALERT = {'icao': 'ae5c54', 'flight': 'TREK994', 'code': '7600', 'alt_baro': 5700,
             'seen_at': '2026-12-24T06:00:25+00:00'}

    def _run(self, *, enabled=True, alerts=None, last_ok=None, last_failed=None, status=200, secret='s3'):
        from tracking.management.commands import ingest_pipeline
        from tracking.services import squawk_alert

        command = ingest_pipeline.Command()
        notifier = mock.Mock()
        notifier.send_push.return_value = status
        plane_history = {**settings.PLANE_HISTORY, 'push': {'secret': secret}}
        with override_settings(PLANE_HISTORY=plane_history), \
             mock.patch('web.models.SiteConfig.load',
                        return_value=mock.Mock(squawk_alert_enabled=enabled)), \
             mock.patch.object(squawk_alert, 'recent_rows', return_value=[]) as recent, \
             mock.patch.object(squawk_alert, 'pick_alerts',
                               return_value=[self.ALERT] if alerts is None else alerts), \
             mock.patch.object(squawk_alert, 'aircraft_details', return_value=(None, 'C30J', None)), \
             mock.patch.object(ingest_pipeline, 'connection') as db, \
             mock.patch.dict(sys.modules, {'notifier': notifier}), \
             mock.patch.object(command.stdout, 'write'), \
             mock.patch.object(command.stderr, 'write') as err:
            cur = db.cursor.return_value.__enter__.return_value
            # 每架機先查兩次 push_log：ok = 1，然後 ok = 0
            cur.fetchone.side_effect = [(last_ok,) if last_ok else None,
                                        (last_failed,) if last_failed else None]
            command._emergency_squawk_push()
        return notifier.send_push, cur, recent, err

    def test_送到就寫_push_log(self):
        send, cur, _, err = self._run()
        send.assert_called_once()
        self.assertEqual(send.call_args[0], ('s3', '⚠ SQUAWK 7600 通訊失效 · TREK994 | AE5C54 | C30J | 5,700 ft'))
        insert_sql, params = cur.execute.call_args[0]
        self.assertIn('INSERT INTO push_log', insert_sql)
        self.assertEqual(params[1:], ['ae5c54', 'TREK994', None, 'SQUAWK-7600', None, 200, 1])
        # dedup 查詢係按 label + icao
        self.assertEqual(cur.execute.call_args_list[0][0][1], ['SQUAWK-7600', 'ae5c54', 1])
        err.assert_not_called()

    def test_送唔到記低失敗(self):
        _, cur, _, _ = self._run(status=None)
        self.assertEqual(cur.execute.call_args[0][1][-2:], [None, 0])

    def test_cooldown_內唔再送(self):
        recent_ok = (datetime.now(timezone.utc) - timedelta(minutes=30)).isoformat()
        send, _, _, _ = self._run(last_ok=recent_ok)
        send.assert_not_called()
        # 啱啱送唔到：隔幾分鐘先再試
        just_failed = (datetime.now(timezone.utc) - timedelta(minutes=2)).isoformat()
        send, _, _, _ = self._run(last_failed=just_failed)
        send.assert_not_called()
        # 6 個鐘之前送過：可以再送
        old_ok = (datetime.now(timezone.utc) - timedelta(minutes=361)).isoformat()
        send, _, _, _ = self._run(last_ok=old_ok)
        send.assert_called_once()

    def test_關咗或者冇_secret_就唔查唔送(self):
        send, _, recent, _ = self._run(enabled=False)
        recent.assert_not_called()
        send.assert_not_called()
        send, _, recent, _ = self._run(secret='')
        recent.assert_not_called()
        send.assert_not_called()

    def test_冇緊急機就唔送(self):
        send, cur, _, _ = self._run(alerts=[])
        send.assert_not_called()
        cur.execute.assert_not_called()

    def test_出錯只係出_warning(self):
        from tracking.management.commands import ingest_pipeline
        command = ingest_pipeline.Command()
        with mock.patch('web.models.SiteConfig.load', side_effect=RuntimeError('DB 死咗')), \
             mock.patch.object(command.stderr, 'write') as err:
            command._emergency_squawk_push()   # 唔可以 raise
        self.assertIn('emergency_squawk_push', err.call_args[0][0])


class FirstSeenPureTests(SimpleTestCase):
    """「第一次見」嘅純函數（tracking/services/first_seen.py）。"""

    NOW = datetime(2026, 12, 24, 6, 0, 30, tzinfo=timezone.utc)

    def _ago(self, seconds):
        return (self.NOW - timedelta(seconds=seconds)).isoformat()

    def test_summarise_數行_攞最近嘅_callsign_同代號(self):
        from tracking.services import first_seen
        seen = first_seen.summarise([
            ('4243bc', None, 'A2', self._ago(130)),
            ('4243bc', 'PEX32G  ', 'A2', self._ago(70)),
            ('4243bc', 'PEX32G  ', 'A2', self._ago(10)),
            ('840d25', 'JA03MP', 'A7', self._ago(10)),
            ('bad', 'X', None, '唔係時間'),
        ])
        s = seen['4243bc']
        self.assertEqual((s.rows, s.flight, s.category, dict(s.designators)), (3, 'PEX32G', 'A2', {'PEX': 2}))
        self.assertEqual((s.first, s.last), (self.NOW - timedelta(seconds=130), self.NOW - timedelta(seconds=10)))
        # 登記號碼式 callsign 唔係航空公司代號
        self.assertEqual(dict(seen['840d25'].designators), {})
        self.assertNotIn('bad', seen)

    def test_最新一行冇_callsign_就用返之前嗰個(self):
        from tracking.services import first_seen
        seen = first_seen.summarise([('a', 'ANA12', None, self._ago(70)), ('a', None, None, self._ago(10))])
        self.assertEqual(seen['a'].flight, 'ANA12')

    def test_訊息格式(self):
        from tracking.services.first_seen import AIRFRAME, AIRLINE, TYPE, message
        self.assertEqual(
            message([AIRFRAME, AIRLINE, TYPE], '4243bc', 'PEX32G', 'VQ-BXG', 'FA8X', 'Pelican Express', '百慕達'),
            '★ 第一次見（新機型、新航空公司、新註冊號）· PEX32G | VQ-BXG | FA8X | Pelican Express | 百慕達\n'
            'https://www.flightradar24.com/data/aircraft/vq-bxg')
        # 私人機用登記號碼做 callsign：唔寫兩次；國家未知唔寫
        self.assertEqual(message([AIRFRAME], 'a0b1c2', 'N8383A', 'N8383A', 'GLF6', None, '未知').split('\n')[0],
                         '★ 第一次見（新註冊號）· N8383A | GLF6')
        self.assertEqual(message([AIRFRAME], '840d25', 'JA03MP', 'JA-03MP').split('\n')[0],
                         '★ 第一次見（新註冊號）· JA03MP')
        # 冇 callsign 用 hex；冇登記就冇 link
        self.assertEqual(message([AIRLINE], 'ae5c54', None), '★ 第一次見（新航空公司）· AE5C54')
        self.assertEqual(message([AIRLINE], 'ae5c54', 'ORF4', None, None, 'Oman Royal Flight'),
                         '★ 第一次見（新航空公司）· ORF4 | AE5C54 | Oman Royal Flight')

    def test_公司名比較唔理標點同長短寫法(self):
        from tracking.services.first_seen import same_company
        self.assertTrue(same_company('Star Flyer', 'Starflyer'))
        self.assertTrue(same_company('Air Astana JSC', 'Air Astana'))
        self.assertFalse(same_company('Air Do', 'As, Opened Joint Stock Company'))
        self.assertFalse(same_company('Kalitta Air', 'Crown Air Systems'))
        self.assertFalse(same_company('', 'Air Do'))

    def test_以前見過嘅界線按_JST_日(self):
        from tracking.services.first_seen import day_start, history_cutoff_day
        # 15:00:30 JST 減 6 個鐘仲係同一日
        self.assertEqual(history_cutoff_day(self.NOW), '2026-12-24')
        # 00:02 JST：6 個鐘前係尋日，所以尋日 23:58 先見到嘅機仲算新
        self.assertEqual(history_cutoff_day(datetime(2026, 12, 23, 15, 2, tzinfo=timezone.utc)), '2026-12-23')
        self.assertEqual(day_start('2026-12-24').isoformat(), '2026-12-24T00:00:00+09:00')

    def test_每款機型攞最早嗰架(self):
        from tracking.services.first_seen import earliest_by_type
        early, late = self.NOW - timedelta(days=30), self.NOW
        first = {'a': (late, 'ANA1'), 'b': (early, None), 'c': (late, None)}
        out = earliest_by_type(first, [('a', 'b738'), ('b', 'B738 '), ('c', '-'), ('zz', 'A320'), ('c', None)])
        self.assertEqual(out, {'B738': ('b', early, None)})


class FirstSeenRunTests(SimpleTestCase):
    """first_seen.run()：DB 嗰啲 helper 全部 patch 走，淨係驗判斷。"""

    NOW = datetime(2026, 12, 24, 6, 0, 30, tzinfo=timezone.utc)
    ALL_ON = {'type': True, 'airline': True, 'airframe': True}
    DEFAULT = {'type': True, 'airline': True, 'airframe': False}

    def _rows(self, icao, flight=None, category='A3', ages=(200, 130, 70, 10)):
        return [(icao, flight, category, (self.NOW - timedelta(seconds=a)).isoformat()) for a in ages]

    def _run(self, rows, *, toggles=None, known=(), registry=None, first_days=None, operators=None,
             type_owner=None, designator_day=None, learning=False, failures=(), status=200, send=True):
        from tracking.services import first_seen
        known = set(known)
        recorded, sent, logged = [], [], []

        def fake_record(kind, value, icao, flight, seen_at, state):
            recorded.append((kind, value, icao, state))
            known.add((kind, value))
            return True

        def fake_send(msg):
            sent.append(msg)
            return status

        patches = {
            'recent_rows': lambda now: rows,
            'known_values': lambda kind, values: {v for v in values if (kind, v) in known},
            'registry_rows': lambda icaos: {i: (registry or {}).get(i) for i in icaos if i in (registry or {})},
            'first_pass_days': lambda icaos: {i: d for i, d in (first_days or {}).items() if i in icaos},
            'earlier_type_owner': lambda aircraft_type, icao, cutoff: type_owner,
            'designator_first_day': lambda code: designator_day,
            'operator_entries': lambda codes: {c: v for c, v in (operators or {}).items() if c in codes},
            'in_learning_period': lambda now: learning,
            'recent_failures': lambda icao, now: list(failures),
            'log_push': lambda now, icao, flight, registration, route, http, ok: logged.append((icao, http, ok)),
            'record': fake_record,
            'callsign_route': lambda flight: None,
        }
        with contextlib.ExitStack() as stack:
            for name, fake in patches.items():
                stack.enter_context(mock.patch.object(first_seen, name, fake))
            results = first_seen.run(self.NOW, toggles or self.ALL_ON, fake_send if send else None)
        return results, recorded, sent, logged

    REG = {'registration': 'VQ-BXG', 'aircraft_type': 'FA8X', 'operator': '', 'country': '百慕達'}

    def test_全部識就乜都唔做(self):
        results, recorded, sent, _ = self._run(
            self._rows('4243bc', 'ANA12'), known={('airframe', '4243bc'), ('airline', 'ANA')})
        self.assertEqual((results, recorded, sent), ([], [], []))

    def test_得一行同非_ICAO_地址唔理(self):
        rows = self._rows('4243bc', ages=(10,)) + self._rows('~12345')
        results, recorded, sent, _ = self._run(rows, registry={'4243bc': self.REG, '~12345': self.REG})
        self.assertEqual((results, recorded, sent), ([], [], []))

    def test_新機身有登記就推_表記低已推(self):
        results, recorded, sent, logged = self._run(
            self._rows('4243bc'), known={('type', 'FA8X')}, registry={'4243bc': self.REG})
        self.assertEqual(len(sent), 1)
        self.assertTrue(sent[0].startswith('★ 第一次見（新註冊號）· 4243BC | VQ-BXG | FA8X | 百慕達'))
        self.assertEqual(recorded, [('airframe', '4243bc', '4243bc', 'pushed')])
        self.assertEqual(logged, [('4243bc', 200, True)])
        self.assertEqual(results, [('4243bc', ['airframe'], 'status=200')])

    def test_新註冊號開關關咗只記低唔推(self):
        results, recorded, sent, _ = self._run(
            self._rows('4243bc'), toggles=self.DEFAULT, known={('type', 'FA8X')}, registry={'4243bc': self.REG})
        self.assertEqual(sent, [])
        self.assertEqual(recorded, [('airframe', '4243bc', '4243bc', 'skipped')])
        self.assertEqual(results, [('4243bc', ['airframe'], 'skipped')])

    def test_未有登記就等_唔記低(self):
        results, recorded, sent, _ = self._run(
            self._rows('4243bc'), registry={'4243bc': {**self.REG, 'registration': ''}})
        self.assertEqual((results, recorded, sent), ([], [], []))

    def test_新機未有_callsign_等到_settle_先推(self):
        fresh = self._rows('4243bc', ages=(70, 10))
        self.assertEqual(self._run(fresh, known={('type', 'FA8X')}, registry={'4243bc': self.REG})[2], [])
        # 有 callsign（兩行）就唔使等
        with_callsign = self._rows('4243bc', 'ANA12', ages=(70, 10))
        sent = self._run(with_callsign, known={('type', 'FA8X'), ('airline', 'ANA')},
                         registry={'4243bc': self.REG})[2]
        self.assertEqual(len(sent), 1)

    def test_以前見過就補做_history_唔推(self):
        results, recorded, sent, _ = self._run(
            self._rows('4243bc'), registry={'4243bc': self.REG}, first_days={'4243bc': '2026-11-02'})
        self.assertEqual(sent, [])
        self.assertEqual(recorded, [('airframe', '4243bc', '4243bc', 'history')])

    def test_地面車唔當新機(self):
        results, recorded, sent, _ = self._run(self._rows('4243bc', category='C2'), registry={'4243bc': self.REG})
        self.assertEqual((recorded, sent), ([], []))

    def test_新機型同新註冊號一齊講_預設開關都會推(self):
        results, recorded, sent, _ = self._run(
            self._rows('4243bc'), toggles=self.DEFAULT, registry={'4243bc': self.REG})
        self.assertEqual(len(sent), 1)
        self.assertIn('（新機型、新註冊號）', sent[0])
        self.assertEqual(sorted(recorded), [('airframe', '4243bc', '4243bc', 'skipped'),
                                            ('type', 'FA8X', '4243bc', 'pushed')])

    def test_機型其實一早有第二架見過就補_history(self):
        results, recorded, sent, _ = self._run(
            self._rows('4243bc'), registry={'4243bc': self.REG}, type_owner=('86d000', '2026-08-01'))
        self.assertIn('（新註冊號）', sent[0])
        self.assertIn(('type', 'FA8X', '86d000', 'history'), recorded)

    def test_同一輪兩架同款新機型_先到先得(self):
        rows = self._rows('4243bc') + self._rows('4243bd')
        registry = {'4243bc': self.REG, '4243bd': {**self.REG, 'registration': 'VQ-BXH'}}
        results, recorded, sent, _ = self._run(rows, registry=registry)
        self.assertIn('新機型', sent[0])
        self.assertNotIn('新機型', sent[1])
        self.assertEqual(sum(1 for r in recorded if r[0] == 'type'), 1)

    def test_新航空公司_識嘅機身都會推(self):
        results, recorded, sent, _ = self._run(
            self._rows('500416', 'VAJ95A'), known={('airframe', '500416')},
            registry={'500416': {'registration': 'T7-TBA', 'aircraft_type': 'GL7T',
                                 'operator': 'Avcon Jet San Marino', 'country': '聖馬力諾'}},
            operators={'VAJ': ('Avcon Jet San Marino', 'vrs')})
        self.assertTrue(sent[0].startswith(
            '★ 第一次見（新航空公司）· VAJ95A | T7-TBA | GL7T | Avcon Jet San Marino | 聖馬力諾'))
        self.assertEqual(recorded, [('airline', 'VAJ', '500416', 'pushed')])

    def test_新航空公司_registry_冇公司名就用代號表個名(self):
        sent = self._run(
            self._rows('4243bc', 'PEX32G'), known={('airframe', '4243bc')}, registry={'4243bc': self.REG},
            operators={'PEX': ('Pelican Express', 'vrs')})[2]
        self.assertIn('| Pelican Express |', sent[0])

    def test_callsign_打錯唔當新航空公司(self):
        # Air Do 嘅機廣播 AOO11：架機已經有第二間公司嘅名
        results, recorded, sent, _ = self._run(
            self._rows('86d6aa', 'AOO11'), known={('airframe', '86d6aa')},
            registry={'86d6aa': {'registration': 'JA612A', 'aircraft_type': 'B763', 'operator': 'Air Do',
                                 'country': '日本'}},
            operators={'AOO': ('As, Opened Joint Stock Company', 'vrs')})
        self.assertEqual((recorded, sent), ([], []))

    def test_唔喺代號表_或者老主顧_或者以前見過_都唔推(self):
        base = {'known': {('airframe', '4243bc')}, 'registry': {'4243bc': self.REG}}
        self.assertEqual(self._run(self._rows('4243bc', 'OBD890'), **base)[1:3], ([], []))
        results, recorded, sent, _ = self._run(
            self._rows('4243bc', 'ANA12'), operators={'ANA': ('All Nippon Airways', 'history')}, **base)
        self.assertEqual((recorded, sent), ([('airline', 'ANA', '4243bc', 'history')], []))
        results, recorded, sent, _ = self._run(
            self._rows('4243bc', 'PEX32G'), operators={'PEX': ('Pelican Express', 'vrs')},
            designator_day='2026-10-01', **base)
        self.assertEqual((recorded, sent), ([('airline', 'PEX', '4243bc', 'history')], []))

    def test_新機未有登記_新航空公司等一陣_之後用_hex_推(self):
        no_reg = {'4243bc': {**self.REG, 'registration': ''}}
        operators = {'PEX': ('Pelican Express', 'vrs')}
        early = self._run(self._rows('4243bc', 'PEX32G', ages=(70, 10)), registry=no_reg, operators=operators)
        self.assertEqual(early[1:3], ([], []))
        results, recorded, sent, _ = self._run(self._rows('4243bc', 'PEX32G'), registry=no_reg, operators=operators)
        self.assertTrue(sent[0].startswith('★ 第一次見（新航空公司）· PEX32G | 4243BC | FA8X | Pelican Express'))
        self.assertEqual(recorded, [('airline', 'PEX', '4243bc', 'pushed')])

    def test_一輪最多推三個_其餘留返下一輪(self):
        rows, registry = [], {}
        for n in range(5):
            rows += self._rows(f'42430{n}')
            registry[f'42430{n}'] = {**self.REG, 'registration': f'VQ-BX{n}'}
        results, recorded, sent, _ = self._run(rows, known={('type', 'FA8X')}, registry=registry)
        self.assertEqual(len(sent), 3)
        self.assertEqual([r[1] for r in recorded], ['424300', '424301', '424302'])

    def test_送唔到唔記低_隔一陣再試_試夠就放棄(self):
        base = {'known': {('type', 'FA8X')}, 'registry': {'4243bc': self.REG}}
        results, recorded, sent, logged = self._run(self._rows('4243bc'), status=None, **base)
        self.assertEqual((recorded, logged), ([], [('4243bc', None, False)]))
        # 啱啱失敗過：今輪唔試
        just = [self.NOW - timedelta(minutes=2)]
        self.assertEqual(self._run(self._rows('4243bc'), failures=just, **base)[2], [])
        # 之前失敗過兩次，今次第三次都唔得：記做 failed
        old = [self.NOW - timedelta(minutes=20), self.NOW - timedelta(minutes=10)]
        results, recorded, sent, _ = self._run(self._rows('4243bc'), failures=old, status=503, **base)
        self.assertEqual(len(sent), 1)
        self.assertEqual(recorded, [('airframe', '4243bc', '4243bc', 'failed')])

    def test_歷史未夠長或者冇_secret_只記低(self):
        base = {'known': {('type', 'FA8X')}, 'registry': {'4243bc': self.REG}}
        results, recorded, sent, _ = self._run(self._rows('4243bc'), learning=True, **base)
        self.assertEqual((recorded, sent), ([('airframe', '4243bc', '4243bc', 'history')], []))
        results, recorded, sent, _ = self._run(self._rows('4243bc'), send=False, **base)
        self.assertEqual((recorded, sent), ([('airframe', '4243bc', '4243bc', 'skipped')], []))


class FirstSeenCommandTests(SimpleTestCase):
    def test_pipeline_傳開關同冇_secret_就唔_send(self):
        from tracking.management.commands import ingest_pipeline
        command = ingest_pipeline.Command()
        cfg = mock.Mock(first_seen_type_enabled=True, first_seen_airline_enabled=True,
                        first_seen_airframe_enabled=False)
        plane_history = {**settings.PLANE_HISTORY, 'push': {'secret': ''}}
        with override_settings(PLANE_HISTORY=plane_history), \
             mock.patch('web.models.SiteConfig.load', return_value=cfg), \
             mock.patch.object(ingest_pipeline.first_seen, 'run',
                               return_value=[('4243bc', ['airline'], 'skipped')]) as run, \
             mock.patch.object(command.stdout, 'write') as out:
            command._first_seen_push()
        _, toggles, send = run.call_args[0]
        self.assertEqual(toggles, {'type': True, 'airline': True, 'airframe': False})
        self.assertIsNone(send)
        self.assertIn('4243bc airline skipped', out.call_args[0][0])

    def test_pipeline_出錯只係出_warning(self):
        from tracking.management.commands import ingest_pipeline
        command = ingest_pipeline.Command()
        with mock.patch('web.models.SiteConfig.load', side_effect=RuntimeError('DB 死咗')), \
             mock.patch.object(command.stderr, 'write') as err:
            command._first_seen_push()
        self.assertIn('first_seen_push', err.call_args[0][0])

    def test_seed_預覽唔寫_apply_只補未有嘅(self):
        from django.core.management import call_command

        from tracking.management.commands import seed_first_seen
        from tracking.models import FirstSeen
        when = datetime(2026, 4, 10, tzinfo=timezone.utc)
        rows = [('airframe', '4243bc', '4243bc', None, when), ('type', 'FA8X', '4243bc', None, when)]
        with mock.patch.object(seed_first_seen.first_seen, 'history_rows', return_value=rows), \
             mock.patch.object(seed_first_seen, 'FirstSeen') as model:
            model.KINDS = FirstSeen.KINDS
            model.objects.values_list.return_value = [('type', 'FA8X')]
            out = StringIO()
            call_command('seed_first_seen', stdout=out)
            model.objects.bulk_create.assert_not_called()
            self.assertIn('機身 1、機型 0、航空公司 0', out.getvalue())
            call_command('seed_first_seen', '--apply', stdout=StringIO())
            created = model.objects.bulk_create.call_args[0][0]
            self.assertEqual(len(created), 1)


class RareScoreTests(SimpleTestCase):
    """每日稀客排行嘅分數同 badge（tracking/services/rare_ranking.py）。"""

    def test_surprisal(self):
        from tracking.services.rare_ranking import surprisal
        self.assertEqual(surprisal(0, 255), 8.0)
        self.assertEqual(surprisal(None, 255), 0.0)
        self.assertEqual(surprisal(255, 255), 0.0)
        self.assertEqual(surprisal(999, 255), 0.0)      # d > N 當 d = N，唔會負數

    def test_第一次嚟嘅普通機啱啱入圍_歷史短就唔入(self):
        from tracking.services.rare_ranking import MIN_SCORE, rank_day
        visitor = {'icao': 'aaaaaa', 'seen': {'airframe': 0, 'type': 255, 'airline': 255, 'country': 255}}
        items, qualified = rank_day([visitor], 255)
        self.assertEqual((qualified, items[0]['score'], items[0]['rank']), (1, MIN_SCORE, 1))
        self.assertEqual(items[0]['badges'], ['new_airframe'])
        seen_100 = {'airframe': 0, 'type': 100, 'airline': 100, 'country': 100}
        self.assertEqual(rank_day([{'icao': 'aaaaaa', 'seen': seen_100}], 100), ([], 0))

    def test_新機型一定排頭(self):
        from tracking.services.rare_ranking import rank_day
        common = {'icao': 'aaaaaa', 'seen': {'airframe': 0, 'type': 255, 'airline': 255, 'country': 255}}
        new_type = {'icao': 'bbbbbb', 'seen': {'airframe': 0, 'type': 0, 'airline': 255, 'country': 255}}
        items, _ = rank_day([common, new_type], 255)
        self.assertEqual([i['icao'] for i in items], ['bbbbbb', 'aaaaaa'])
        self.assertEqual(items[0]['score'], 12.0)
        self.assertEqual(items[0]['badges'], ['new_type', 'new_airframe'])
        self.assertEqual(items[0]['reason'], 'type')

    def test_badge_門檻同次序(self):
        from tracking.services.rare_ranking import badges_for, score_visitor
        seen = {'type': 31, 'airline': 32, 'country': 0, 'airframe': 2}     # N = 255：31 日啱啱 3 bit
        self.assertEqual(badges_for(seen, score_visitor(seen, 255)[1]), ['rare_type', 'new_country', 'rare_airframe'])
        seen = {'type': None, 'airline': None, 'country': 255, 'airframe': 3}
        self.assertEqual(badges_for(seen, score_visitor(seen, 255)[1]), [])

    def test_冇_badge_就用主因_同分次序係機型先(self):
        from tracking.services.rare_ranking import rank_day
        # 機型同公司各見過 8 日（各 4.83 bit，同分）：主因攞機型
        seen = {'airframe': 200, 'type': 8, 'airline': 8, 'country': 255}
        item = rank_day([{'icao': 'aaaaaa', 'seen': seen}], 255)[0][0]
        self.assertEqual(item['reason'], 'type')
        # 機身見過 3 日（冇 badge）但分數夠：補 rare_ + 主因
        seen = {'airframe': 3, 'type': 60, 'airline': 60, 'country': 255}
        item = rank_day([{'icao': 'aaaaaa', 'seen': seen}], 255, min_score=1)[0][0]
        self.assertEqual(item['badges'], ['rare_airframe'])

    def test_排序_截斷_入圍總數(self):
        from tracking.services.rare_ranking import rank_day
        visitors = [{'icao': f'{n:06x}', 'seen': {'airframe': 0, 'type': n, 'airline': 255, 'country': 255}}
                    for n in (5, 0, 3, 0)]
        items, qualified = rank_day(visitors, 255, list_size=3)
        self.assertEqual(qualified, 4)
        self.assertEqual([(i['rank'], i['icao']) for i in items], [(1, '000000'), (2, '000000'), (3, '000003')])

    def test_航空公司_key_按代號_冇代號先用名(self):
        from tracking.services.rare_ranking import airline_of
        names = {'ANA': 'All Nippon Airways'}
        codes = {'All Nippon Airways': 'ANA', 'Thai Vietjet Air': 'TVJ'}
        # 有 callsign：key 係最多嗰個代號（同票取字母序細）；顯示用 registry 個名
        self.assertEqual(airline_of('Avcon Jet San Marino', {'VAJ': 2, 'AOJ': 2}, names),
                         ('c:AOJ', 'Avcon Jet San Marino'))
        self.assertEqual(airline_of('', {'ANA': 9, 'AKX': 1}, names), ('c:ANA', 'All Nippon Airways'))
        self.assertEqual(airline_of('-', {'JML': 1}, names), ('c:JML', 'JML'))
        # 冇 callsign：個名對得返代號就同嗰個代號計埋一齊
        self.assertEqual(airline_of('Thai Vietjet Air', None, names, codes), ('c:TVJ', 'Thai Vietjet Air'))
        self.assertEqual(airline_of('Metrojet (Hong Kong)', {}, names, codes),
                         ('n:Metrojet (Hong Kong)', 'Metrojet (Hong Kong)'))
        self.assertIsNone(airline_of(None, None, names, codes))


class RareHistoryTests(SimpleTestCase):
    """rank_history()：順住日子行，當日自己唔計入自己嘅「之前見過」。"""

    def _history(self):
        from tracking.services import rare_ranking
        days = [f'2026-12-{d:02d}' for d in range(1, 7)]
        pairs, details = [], []
        for day in days:
            pairs.append(('840001', day))                       # 日日嚟嘅 ANA
            details.append((day, '840001', 'ANA12', 'A3', f'{day}T01:00:00+00:00', f'{day}T02:00:00+00:00', None))
        last = days[-1]
        extra = [('500416', 'VAJ95A', 'A2'),        # 新機型、新代號
                 ('~12345', 'X1', 'A1'),            # 唔係 ICAO 地址
                 ('c2c2c2', None, 'C2'),            # 地面車
                 ('eeeeee', None, None),            # 乜都認唔到
                 ('840002', 'ANA34', 'A3')]         # 第一次嚟，冇機型資料
        for icao, flight, category in extra:
            pairs.append((icao, last))
            operator = 'ANA Wings' if icao == '840002' else '-'
            details.append((last, icao, flight, category, f'{last}T03:00:00+00:00', f'{last}T03:10:00+00:00',
                            operator))
        details.append((last, '500416', 'VAJ95A', 'A2', f'{last}T09:00:00+09:00', f'{last}T13:30:00+09:00',
                        'Somebody Else'))
        flights = [('840001', 'ANA12', 6), ('500416', 'VAJ95A', 2), ('840002', 'ANA34', 1), ('~12345', 'X1', 1)]
        return rare_ranking.collect_history(pairs, flights, details), last

    REGISTRY = {'840001': ('JA801A', '日本', 'B789', 'All Nippon Airways'),
                '500416': ('T7-TBA', '聖馬力諾', 'GL7T', 'Avcon Jet San Marino'),
                'c2c2c2': ('TUG1', '日本', '', ''),
                '840002': ('JA802A', '日本', '', '')}

    def test_新機排第一_常客同雜訊唔入榜(self):
        from tracking.services import rare_ranking
        history, last = self._history()
        result = rare_ranking.rank_history(history, self.REGISTRY, {'ANA': 'All Nippon Airways'}, {last},
                                           military=lambda icao: False)
        self.assertEqual(list(result), [last])                  # 只有 keep 入面嘅日有輸出
        day = result[last]
        self.assertEqual((day['baseline_days'], day['visitors']), (5, 6))
        top = day['items'][0]
        self.assertEqual((top['icao'], top['rank'], top['registration'], top['airline']),
                         ('500416', 1, 'T7-TBA', 'Avcon Jet San Marino'))
        self.assertEqual(top['seen'], {'airframe': 0, 'type': 0, 'airline': 0, 'country': 0})
        self.assertEqual(top['badges'], ['new_type', 'new_airline', 'new_country', 'new_airframe'])
        self.assertEqual((top['passes'], top['flight']), (2, 'VAJ95A'))
        # 時間有 UTC 同 JST 兩種寫法：按真時間比，唔係按字串
        self.assertEqual((top['first_seen'], top['last_seen']),
                         (f'{last}T00:00:00+00:00', f'{last}T04:30:00+00:00'))
        icaos = [i['icao'] for i in day['items']]
        self.assertNotIn('840001', icaos)
        for noise in ('~12345', 'c2c2c2', 'eeeeee'):
            self.assertNotIn(noise, icaos)
        # 數晒全部候選（唔止上榜嗰啲）
        self.assertEqual(day['counts'], {'new_type': 1, 'new_airline': 1, 'new_country': 1, 'new_airframe': 2})

    def test_冇機型資料照靠其他維度計(self):
        from tracking.services import rare_ranking
        history, last = self._history()
        result = rare_ranking.rank_history(history, self.REGISTRY, {}, {last}, military=lambda icao: False)
        # N 得 5 日：第一次嚟嘅 ANA 機 0.5 × log2(6) = 1.29 分，入唔到圍；但 seen 要啱
        self.assertEqual([i['icao'] for i in result[last]['items']], ['500416'])
        history.days.append('2026-12-07')
        history.day_icaos['2026-12-07'] = {'840002'}
        history.details['2026-12-07'] = {'840002': {'passes': 1, 'flights': Counter({'ANA34': 1}),
                                                    'categories': Counter(), 'operators': Counter(),
                                                    'first': None, 'last': None}}
        with mock.patch.object(rare_ranking, 'MIN_SCORE', 0):
            result = rare_ranking.rank_history(history, self.REGISTRY, {}, {'2026-12-07'},
                                               military=lambda icao: False)
        item = result['2026-12-07']['items'][0]
        self.assertEqual(item['seen'], {'airframe': 1, 'type': None, 'airline': 6, 'country': 6})
        self.assertEqual(item['airline'], 'ANA')            # 冇名：顯示代號

    def test_公司名次序_registry_先_跟住當日_pass_再到歷史寫法(self):
        from tracking.services import rare_ranking
        history, last = self._history()
        with mock.patch.object(rare_ranking, 'MIN_SCORE', 0):
            result = rare_ranking.rank_history(history, self.REGISTRY, {'ANA': 'All Nippon Airways'}, {last},
                                               military=lambda icao: False)
        names = {i['icao']: i['airline'] for i in result[last]['items']}
        self.assertEqual(names['500416'], 'Avcon Jet San Marino')      # registry 有名，唔理 pass 寫乜
        self.assertEqual(names['840002'], 'ANA Wings')                 # registry 冇名：用當日 pass 嗰個
        self.assertEqual(names['840001'], 'All Nippon Airways')
        registry = dict(self.REGISTRY, **{'840001': ('JA801A', '日本', 'B789', '')})
        with mock.patch.object(rare_ranking, 'MIN_SCORE', 0):
            result = rare_ranking.rank_history(history, registry, {'ANA': 'All Nippon Airways'}, {last},
                                               military=lambda icao: False)
        names = {i['icao']: i['airline'] for i in result[last]['items']}
        self.assertEqual(names['840001'], 'All Nippon Airways')        # 兩樣都冇：代號嘅歷史寫法

    def test_第一次見記錄只補_badge_唔改分數次序(self):
        from tracking.services.rare_ranking import overlay_events
        day = {'items': [{'icao': 'a', 'score': 9.0, 'badges': ['rare_airline', 'rare_airframe']},
                         {'icao': 'b', 'score': 5.0, 'badges': ['new_airframe']}]}
        overlay_events(day, [('airline', 'a'), ('airframe', 'b'), ('type', 'zz'), ('other', 'a')])
        self.assertEqual(day['items'][0]['badges'], ['new_airline', 'rare_airline', 'rare_airframe'])
        self.assertEqual(day['items'][1]['badges'], ['new_airframe'])
        self.assertEqual([i['score'] for i in day['items']], [9.0, 5.0])


class RareFirstSeenEventsTests(SimpleTestCase):
    def test_按_JST_日分_唔計由舊資料補返嘅記錄(self):
        from tracking.models import FirstSeen
        from tracking.services import rare_ranking
        rows = [('airline', 'aaaaaa', datetime(2026, 12, 22, 14, 59, tzinfo=timezone.utc)),     # JST 12-22 23:59
                ('airframe', 'aaaaaa', datetime(2026, 12, 22, 15, 0, tzinfo=timezone.utc)),     # JST 12-23 00:00
                ('type', 'bbbbbb', datetime(2026, 12, 23, 3, 0, tzinfo=timezone.utc))]
        with mock.patch.object(rare_ranking.FirstSeen, 'objects') as objects:
            chain = objects.filter.return_value.exclude
            chain.return_value.values_list.return_value = rows
            got = rare_ranking.load_first_seen_events(['2026-12-22', '2026-12-23'])
        self.assertEqual(got, {'2026-12-22': [('airline', 'aaaaaa')],
                               '2026-12-23': [('airframe', 'aaaaaa'), ('type', 'bbbbbb')]})
        chain.assert_called_once_with(status=FirstSeen.HISTORY)
        bounds = objects.filter.call_args.kwargs
        self.assertEqual(bounds['seen_at__gte'].astimezone(timezone.utc), datetime(2026, 12, 21, 15, tzinfo=timezone.utc))
        self.assertEqual(bounds['seen_at__lt'].astimezone(timezone.utc), datetime(2026, 12, 23, 15, tzinfo=timezone.utc))
        self.assertEqual(rare_ranking.load_first_seen_events([]), {})


class RareSnapshotTests(SimpleTestCase):
    def _snapshot(self, tmp, payload):
        from tracking.services import json_snapshot, rare_ranking
        path = Path(tmp) / 'rare-ranking.json'
        json_snapshot.write_json_atomic(path, payload)
        return mock.patch.object(rare_ranking, '_CACHE', json_snapshot.JsonFileCache(path, rare_ranking._valid))

    def test_讀返寫出嚟嘅檔_日子範圍(self):
        from tracking.services import rare_ranking
        days = {'2026-12-22': {'baseline_days': 255, 'visitors': 850, 'qualified': 36, 'counts': {},
                               'items': [{'icao': '500416', 'rank': 1}]}}
        snapshot = {'version': rare_ranking.RANK_VERSION, 'generated_at': '2026-12-24T05:00:00+00:00', 'days': days}
        with tempfile.TemporaryDirectory() as tmp, self._snapshot(tmp, snapshot):
            got = rare_ranking.get_day('2026-12-22', today_jst='2026-12-24')
            self.assertEqual((got['pending'], got['qualified'], got['items'][0]['icao']), (False, 36, '500416'))
            self.assertEqual(got['available'], {'from': '2026-12-22', 'to': '2026-12-24'})
            # 範圍內但未計（例如啱啱過咗午夜）
            pending = rare_ranking.get_day('2026-12-24', today_jst='2026-12-24')
            self.assertEqual((pending['pending'], pending['items']), (True, []))
            for day in ('2026-12-21', '2026-12-25'):
                with self.assertRaises(rare_ranking.RareDayOutOfRange) as ctx:
                    rare_ranking.get_day(day, today_jst='2026-12-24')
                self.assertEqual((ctx.exception.available_from, ctx.exception.available_to),
                                 ('2026-12-22', '2026-12-24'))
            # 暫存檔冇留低
            self.assertEqual([p.name for p in Path(tmp).iterdir()], ['rare-ranking.json'])

    def test_未有檔或者版本唔啱就係未準備好(self):
        from tracking.services import json_snapshot, rare_ranking
        with tempfile.TemporaryDirectory() as tmp:
            missing = json_snapshot.JsonFileCache(Path(tmp) / 'nope.json', rare_ranking._valid)
            with mock.patch.object(rare_ranking, '_CACHE', missing), \
                 self.assertRaises(rare_ranking.SnapshotUnavailable):
                rare_ranking.get_day('2026-12-22')
            with self._snapshot(tmp, {'version': 0, 'days': {}}), \
                 self.assertRaises(rare_ranking.SnapshotUnavailable):
                rare_ranking.get_day('2026-12-22')


class RefreshStatsCacheCommandTests(SimpleTestCase):
    def _call(self, *args, stats=None, rare=None):
        from django.core.management import call_command

        from tracking.management.commands import refresh_stats_cache as command
        ok = {'duration_seconds': 0.1}
        with mock.patch.object(command, 'refresh_stats_cache', side_effect=stats, return_value=ok) as stats_mock, \
             mock.patch.object(command.rare_ranking, 'refresh_rare_ranking', side_effect=rare,
                               return_value=ok) as rare_mock:
            out = StringIO()
            try:
                call_command('refresh_stats_cache', *args, stdout=out)
                error = None
            except Exception as e:
                error = e
        return stats_mock, rare_mock, out.getvalue(), error

    def test_預設兩樣都做_only_淨係做一樣(self):
        stats, rare, out, error = self._call()
        self.assertEqual((stats.call_count, rare.call_count, error), (1, 1, None))
        self.assertIn('統計 cache 已更新', out)
        self.assertIn('稀客排行已更新', out)
        stats, rare, _, _ = self._call('--only', 'rare')
        self.assertEqual((stats.call_count, rare.call_count), (0, 1))
        stats, rare, _, _ = self._call('--only', 'stats')
        self.assertEqual((stats.call_count, rare.call_count), (1, 0))

    def test_一樣失敗唔阻另一樣_最後照報錯(self):
        from django.core.management.base import CommandError
        from django.db import DatabaseError
        boom = RuntimeError('stats 爆咗')
        stats, rare, out, error = self._call(stats=boom)
        self.assertEqual(rare.call_count, 1)
        self.assertIn('稀客排行已更新', out)
        self.assertIs(error, boom)
        stats, rare, out, error = self._call(rare=DatabaseError('read timed out'))
        self.assertIn('統計 cache 已更新', out)
        self.assertIsInstance(error, CommandError)
        self.assertIn('稀客排行', str(error))


def _year_pass(icao, first, *, minutes=5, flight='', operator=None, category='A3', alt=30000, gs=400,
               origin=None, destination=None):
    """一行 aircraft_passes（欄位次序 = year_review.PASS_COLUMNS）；first 係 ISO 字串。"""
    last = (datetime.fromisoformat(first) + timedelta(minutes=minutes)).isoformat()
    return (icao, flight, operator, category, first, last, alt, gs, origin, destination)


class YearAggregatorTests(SimpleTestCase):
    """年度回顧嘅聚合（純計算）。"""

    REGISTRY = {
        'aaa001': ('JA001A', '日本', 'B738', 'Air Alpha'),
        'aaa002': ('JA002A', '日本', 'B738', ''),
        'bbb001': ('N1BB', '美國', 'GLF6', ''),
        'ccc001': ('C-GCCC', '加拿大', 'S61', ''),
        'ae0001': ('00-0001', '美國', 'C17', ''),
        'ddd001': ('', '', '', ''),
    }

    def _aggregate(self, days, **kwargs):
        from tracking.services import year_review
        aggregator = year_review.YearAggregator(2026, self.REGISTRY, {'BBB': 'Bravo Jets'})
        for day, rows in days:
            aggregator.add_day(day, rows)
        return aggregator.result(**kwargs)

    def test_冇資料回_None(self):
        self.assertIsNone(self._aggregate([]))

    def test_總數_每月_日曆_新出現(self):
        got = self._aggregate([
            ('2026-04-30', [_year_pass('aaa001', '2026-04-30T01:00:00+00:00'),
                            _year_pass('aaa001', '2026-04-30T05:00:00+00:00'),
                            _year_pass('aaa002', '2026-04-30T02:00:00+00:00')]),
            ('2026-05-01', [_year_pass('aaa001', '2026-05-01T01:00:00+00:00'),
                            _year_pass('bbb001', '2026-05-01T03:00:00+00:00')]),
        ], first_day_by_icao={'aaa001': '2025-12-01', 'aaa002': '2026-04-30', 'bbb001': '2026-05-01'},
            data_since='2025-12-01')
        self.assertEqual(got['period'], {'from': '2026-04-30', 'to': '2026-05-01', 'days': 2,
                                         'data_since': '2025-12-01', 'partial': False})
        self.assertEqual(got['totals'], {'passes': 5, 'aircraft': 3, 'types': 2, 'airlines': 1, 'countries': 2,
                                         'routes': 0})
        # aaa001 舊年已經見過，唔算今年新出現
        self.assertEqual(got['months'], [
            {'month': '2026-04', 'passes': 3, 'aircraft': 2, 'days': 1, 'new_aircraft': 1},
            {'month': '2026-05', 'passes': 2, 'aircraft': 2, 'days': 1, 'new_aircraft': 1}])
        self.assertEqual(got['calendar'], [{'date': '2026-04-30', 'count': 3}, {'date': '2026-05-01', 'count': 2}])
        self.assertEqual(got['busiest_days'][0], {'date': '2026-04-30', 'passes': 3, 'aircraft': 2})
        # 架數打和：早嗰日先
        self.assertEqual([d['date'] for d in got['most_aircraft_days']], ['2026-04-30', '2026-05-01'])
        self.assertEqual(got['aircraft']['top'][0], {
            'icao': 'aaa001', 'registration': 'JA001A', 'type': 'B738', 'airline': 'Air Alpha', 'country': '日本',
            'passes': 3, 'days': 2})
        self.assertEqual(got['countries']['top'], [{'name': '日本', 'aircraft': 2, 'passes': 4},
                                                   {'name': '美國', 'aircraft': 1, 'passes': 1}])

    def test_資料由年中開始就標明唔係成年(self):
        got = self._aggregate([('2026-04-10', [_year_pass('aaa001', '2026-04-10T05:00:00+00:00')])],
                              data_since='2026-04-10')
        self.assertTrue(got['period']['partial'])

    def test_時段用_JST_時間欄有唔同時區都計啱(self):
        got = self._aggregate([('2026-05-02', [
            _year_pass('aaa001', '2026-05-01T15:30:00+00:00'),      # JST 00:30
            _year_pass('aaa001', '2026-05-02T08:10:00+09:00'),      # JST 08:10
            _year_pass('aaa002', '2026-05-01T23:59:59.999999+00:00'),   # JST 08:59
        ])])
        self.assertEqual((got['hours'][0], got['hours'][8], sum(got['hours'])), (1, 2, 3))

    def test_航空公司逐個_pass_定_pass_名先_registry_再到_callsign(self):
        got = self._aggregate([('2026-05-01', [
            _year_pass('aaa001', '2026-05-01T01:00:00+00:00', operator='Wet Lease Co'),    # pass 自己有名
            _year_pass('aaa001', '2026-05-01T03:00:00+00:00', operator='(unknown)'),       # 佔位字 → registry
            _year_pass('bbb001', '2026-05-01T04:00:00+00:00', flight='BBB12 '),            # 得 callsign
            _year_pass('bbb001', '2026-05-01T06:00:00+00:00', flight='N1BB'),              # 乜都冇
            _year_pass('ddd001', '2026-05-01T07:00:00+00:00', flight='ZZZ99'),             # 代號冇歷史名
        ])])
        self.assertEqual({a['name']: (a['passes'], a['aircraft']) for a in got['airlines']['top']},
                         {'Wet Lease Co': (1, 1), 'Air Alpha': (1, 1), 'Bravo Jets': (1, 1)})
        self.assertEqual(got['totals']['airlines'], 3)
        self.assertEqual(got['quality'], {'airline_known_pct': 60.0, 'type_known_pct': 80.0, 'route_known_pct': 0.0})
        # 機身顯示嘅公司：registry 有就用 registry，冇就用呢年最常見嗰個
        top = {a['icao']: a['airline'] for a in got['aircraft']['top']}
        self.assertEqual((top['aaa001'], top['bbb001'], top['ddd001']), ('Air Alpha', 'Bravo Jets', ''))

    def test_航線要兩頭都有先計(self):
        got = self._aggregate([('2026-05-01', [
            _year_pass('aaa001', '2026-05-01T01:00:00+00:00', origin='Tokyo (HND)', destination='Sapporo (CTS)'),
            _year_pass('aaa001', '2026-05-01T03:00:00+00:00', origin='Tokyo (HND)', destination='Sapporo (CTS)'),
            _year_pass('aaa002', '2026-05-01T04:00:00+00:00', origin='Tokyo (HND)', destination=''),
            _year_pass('aaa002', '2026-05-01T06:00:00+00:00', origin='Osaka (ITM)', destination='Tokyo (HND)'),
        ])])
        self.assertEqual(got['routes']['top'], [
            {'from': 'Tokyo (HND)', 'to': 'Sapporo (CTS)', 'passes': 2},
            {'from': 'Osaka (ITM)', 'to': 'Tokyo (HND)', 'passes': 1}])
        self.assertEqual((got['totals']['routes'], got['quality']['route_known_pct']), (2, 75.0))

    def test_紀錄_超過速度上限唔計_高度去到上限要標明_打和早嗰個先(self):
        got = self._aggregate([
            ('2026-05-01', [
                _year_pass('aaa002', '2026-05-01T02:00:00+00:00', minutes=40, alt=41000, gs=520, flight='AAA2'),
                _year_pass('aaa001', '2026-05-01T02:00:00+00:00', minutes=40, alt=41000, gs=950),   # 速度係雜訊
                _year_pass('bbb001', '2026-05-01T09:00:00+00:00', minutes=90, alt=None, gs=None),
            ]),
            ('2026-05-02', [_year_pass('ccc001', '2026-05-02T01:00:00+00:00', alt=41000, gs=520)]),
        ])
        records = got['records']
        # 最快：950 kt 嗰個唔計；520 kt 兩個打和，早嗰個（aaa002）贏
        self.assertEqual((records['fastest']['icao'], records['fastest']['gs_kt'], records['fastest']['date'],
                          records['fastest']['flight']), ('aaa002', 520.0, '2026-05-01', 'AAA2'))
        # 最高：同一刻兩架打和 → icao 細嗰個
        self.assertEqual((records['highest']['icao'], records['highest']['alt_ft'], records['highest']['alt_capped']),
                         ('aaa001', 41000, False))
        self.assertEqual((records['longest']['icao'], records['longest']['seconds']), ('bbb001', 5400))
        # 全年第一架：同一個時間就 icao 細嗰個
        self.assertEqual((records['first_pass']['icao'], records['first_pass']['at']),
                         ('aaa001', '2026-05-01T02:00:00+00:00'))

    def test_最高等於記錄上限就標_alt_capped_超過上限當雜訊(self):
        from src import feed_filters
        cap = feed_filters.ALT_BARO_RANGE[1]
        got = self._aggregate([('2026-05-01', [
            _year_pass('aaa001', '2026-05-01T02:00:00+00:00', alt=cap),
            _year_pass('aaa002', '2026-05-01T03:00:00+00:00', alt=cap + 5000),
        ])])
        self.assertEqual((got['records']['highest']['icao'], got['records']['highest']['alt_ft'],
                          got['records']['highest']['alt_capped']), ('aaa001', cap, True))

    def test_只見過一次嘅機_同款機愈少愈稀有_近期先(self):
        got = self._aggregate([
            ('2026-05-01', [_year_pass('aaa001', '2026-05-01T01:00:00+00:00'),     # B738 有兩架
                            _year_pass('ccc001', '2026-05-01T02:00:00+00:00'),     # S61 得一架
                            _year_pass('ddd001', '2026-05-01T03:00:00+00:00')]),   # 冇註冊號：唔入榜
            ('2026-06-01', [_year_pass('aaa002', '2026-06-01T01:00:00+00:00'),
                            _year_pass('aaa002', '2026-06-01T05:00:00+00:00'),     # 兩次：唔係「一次」
                            _year_pass('bbb001', '2026-06-01T02:00:00+00:00')]),   # GLF6 得一架，日子近啲
        ])
        self.assertEqual(got['aircraft']['once'], {'one_pass': 4, 'one_day': 5})
        self.assertEqual([(a['icao'], a['date'], a['type_airframes']) for a in got['aircraft']['rare']],
                         [('bbb001', '2026-06-01', 1), ('ccc001', '2026-05-01', 1), ('aaa001', '2026-05-01', 2)])

    def test_稀有機型同航空公司_班次少先_附例子(self):
        got = self._aggregate([
            ('2026-05-01', [_year_pass('aaa001', '2026-05-01T01:00:00+00:00'),
                            _year_pass('aaa002', '2026-05-01T02:00:00+00:00', operator='Air Alpha'),
                            _year_pass('ccc001', '2026-05-01T03:00:00+00:00', operator='Heli Co')]),
            ('2026-06-01', [_year_pass('bbb001', '2026-06-01T01:00:00+00:00', flight='BBB7')]),
        ])
        self.assertEqual([(t['name'], t['passes'], t['aircraft'], t['example']['icao'], t['example']['date'])
                          for t in got['types']['rare']],
                         [('GLF6', 1, 1, 'bbb001', '2026-06-01'), ('S61', 1, 1, 'ccc001', '2026-05-01'),
                          ('B738', 2, 2, 'aaa001', '2026-05-01')])
        self.assertEqual(got['types']['once'], 2)
        self.assertEqual([(a['name'], a['passes']) for a in got['airlines']['rare']],
                         [('Bravo Jets', 1), ('Heli Co', 1), ('Air Alpha', 2)])
        self.assertEqual(got['airlines']['rare'][0]['example'],
                         {'icao': 'bbb001', 'registration': 'N1BB', 'type': 'GLF6', 'date': '2026-06-01'})
        self.assertEqual(got['airlines']['once'], 2)
        self.assertEqual(got['types']['top'][0], {'name': 'B738', 'passes': 2, 'aircraft': 2})

    def test_美軍同直升機(self):
        got = self._aggregate([
            ('2026-05-01', [_year_pass('ae0001', '2026-05-01T01:00:00+00:00'),
                            _year_pass('ae0001', '2026-05-01T04:00:00+00:00'),
                            _year_pass('ccc001', '2026-05-01T02:00:00+00:00', category='A7'),
                            _year_pass('ddd001', '2026-05-01T03:00:00+00:00', category='A7')]),
            ('2026-05-02', [_year_pass('ccc001', '2026-05-02T02:00:00+00:00', category='A7'),
                            _year_pass('bbb001', '2026-05-02T03:00:00+00:00', category='A7')]),
        ])
        self.assertEqual((got['military']['aircraft'], got['military']['passes']), (1, 2))
        self.assertEqual(got['military']['top'], [{'icao': 'ae0001', 'registration': '00-0001', 'type': 'C17',
                                                   'airline': '', 'country': '美國', 'passes': 2, 'days': 1}])
        # 最多直升機嗰日打和：早嗰日
        self.assertEqual(got['helicopters'], {'aircraft': 3, 'passes': 4,
                                              'best_day': {'date': '2026-05-01', 'aircraft': 2}})

    def test_冇直升機冇軍機都出得(self):
        got = self._aggregate([('2026-05-01', [_year_pass('aaa001', '2026-05-01T01:00:00+00:00')])])
        self.assertEqual(got['helicopters'], {'aircraft': 0, 'passes': 0, 'best_day': None})
        self.assertEqual(got['military'], {'aircraft': 0, 'passes': 0, 'top': []})


class YearStateTests(SimpleTestCase):
    def test_今年照計_翌年頭七日仲重算_之後定稿(self):
        from datetime import date

        from tracking.services import year_review
        self.assertEqual(year_review.year_state(2026, date(2025, 12, 31)), 'future')
        self.assertEqual(year_review.year_state(2026, date(2026, 1, 1)), 'running')
        self.assertEqual(year_review.year_state(2026, date(2026, 12, 31)), 'running')
        self.assertEqual(year_review.year_state(2026, date(2027, 1, 1)), 'settling')
        self.assertEqual(year_review.year_state(2026, date(2027, 1, 7)), 'settling')
        self.assertEqual(year_review.year_state(2026, date(2027, 1, 8)), 'closed')
        self.assertEqual(year_review.year_state(2026, date(2030, 6, 1)), 'closed')

    def test_預設年份_新年頭唔好跳去得幾日資料嗰年(self):
        from tracking.services import year_review
        self.assertEqual(year_review.default_year({2026: 257, 2027: 3}), 2026)
        self.assertEqual(year_review.default_year({2026: 257, 2027: 30}), 2027)
        self.assertEqual(year_review.default_year({2026: 12}), 2026)       # 全部唔夠就揀最新
        self.assertEqual(year_review.default_year({2026: 12, 2027: 2}), 2027)
        self.assertIsNone(year_review.default_year({}))


class YearRangeTests(SimpleTestCase):
    """年度回顧嘅「最遠距離」：唔可以掂接收機真座標，亦唔可以俾一粒爛座標變成紀錄。"""

    RX = {'lat': 12.3412345, 'lon': 45.6787654}   # 亂作嘅座標（唔係日本）
    CENTRE = (12.35, 45.70)                        # 化整到 0.05° 格

    @staticmethod
    def _ts(text):
        return datetime.fromisoformat(text).timestamp()

    def test_圓心係化整咗嘅位置_冇設定就冇(self):
        from tracking.services import year_review
        with self.settings(PLANE_HISTORY={'receiver': self.RX}):
            centre = year_review.public_centre()
        self.assertAlmostEqual(centre[0], self.CENTRE[0])
        self.assertAlmostEqual(centre[1], self.CENTRE[1])
        for config in ({}, {'receiver': {}}, {'receiver': {'lat': 12.3}}):
            with self.settings(PLANE_HISTORY=config):
                self.assertIsNone(year_review.public_centre())

    def test_要有相鄰嘅點佐證先計(self):
        from tracking.services import year_review
        t0 = self._ts('2026-10-03T03:00:00+00:00')
        points = [
            (t0, 'aaa001', 12.35, 46.70, 'AAA1 '), (t0 + 30, 'aaa001', 12.35, 46.73, 'AAA1 '),   # 正常航跡
            (t0, 'bbb001', 12.35, 48.40, ''),                                                    # 單獨一點
            (t0, 'ccc001', 12.35, 48.90, ''), (t0 + 30, 'ccc001', 12.35, 50.40, ''),             # 鄰點超出上限
            (t0, 'ddd001', 12.35, 48.00, ''), (t0 + 10, 'ddd001', 12.35, 49.00, ''),             # 10 秒飛 100 km
            (t0, 'eee001', 12.35, 48.20, ''), (t0 + 1300, 'eee001', 12.35, 48.21, ''),           # 隔得太耐
            (t0, 'fff001', 12.35, 50.60, ''), (t0 + 30, 'fff001', 12.35, 50.63, ''),             # 兩點都超出上限
        ]
        got = year_review.summarise_positions(points, self.CENTRE)
        self.assertEqual(list(got), ['2026-10-03'])
        expected = year_review._haversine_km(12.35, 45.70, 12.35, 46.73)
        self.assertEqual(got['2026-10-03'], {'km': round(expected, 3), 'icao': 'aaa001', 'flight': 'AAA1'})

    def test_相鄰兩點其中一邊合理就得(self):
        from tracking.services import year_review
        t0 = self._ts('2026-10-03T03:00:00+00:00')
        # 前一點係跳咗位嘅雜訊，後一點正常 → 中間嗰點照計
        points = [(t0, 'aaa001', 12.35, 49.00, ''), (t0 + 10, 'aaa001', 12.35, 47.00, ''),
                  (t0 + 40, 'aaa001', 12.35, 47.03, '')]
        got = year_review.summarise_positions(points, self.CENTRE)
        self.assertEqual(got['2026-10-03']['km'], round(year_review._haversine_km(12.35, 45.70, 12.35, 47.03), 3))

    def test_按_JST_日分(self):
        from tracking.services import year_review
        points = [(self._ts('2026-10-03T14:59:50+00:00'), 'aaa001', 12.35, 46.70, ''),
                  (self._ts('2026-10-03T15:00:10+00:00'), 'aaa001', 12.35, 46.72, '')]
        got = year_review.summarise_positions(points, self.CENTRE)
        self.assertEqual(sorted(got), ['2026-10-03', '2026-10-04'])

    @staticmethod
    def _archive(directory, day, rows):
        path = Path(directory) / f'sightings-{day}.jsonl.gz'
        with gzip.open(path, 'wt', encoding='utf-8') as fh:
            for seen_at, icao, lat, lon in rows:
                fh.write(json.dumps({'id': 1, 'seen_at': seen_at, 'icao': icao, 'flight': 'TST1 ', 'lat': lat,
                                     'lon': lon, 'raw_json': '{}'}) + '\n')
        return path

    def _block(self, tmp, **kwargs):
        from tracking.services import year_review
        identity = lambda icao: {'icao': icao, 'registration': 'JA001A', 'type': 'B738', 'airline': '',   # noqa: E731
                                 'country': '日本'}
        # 鏡像指去一個唔存在嘅目錄：呢度淨係試存檔嗰邊，唔好讀到本機真嘅 data/globe_history/
        with mock.patch.object(year_review, 'RANGE_CACHE_PATH', Path(tmp) / 'out' / 'range-cache.json'), \
                mock.patch.object(year_review.globe_history, 'MIRROR_DIR', Path(tmp) / 'no-mirror'):
            return year_review.range_block(2026, kwargs.pop('through', '2026-12-31'), identity,
                                           archive_dir=Path(tmp), **kwargs)

    def test_出到去嘅距離由化整咗嘅位置計_整數_冇座標(self):
        from tracking.services import year_review
        with tempfile.TemporaryDirectory() as tmp:
            self._archive(tmp, '2026-10-03', [
                ('2026-10-03T03:00:00.000000+00:00', 'aaa001', 12.35, 47.70),
                ('2026-10-03T03:00:30.000000+00:00', 'aaa001', 12.35, 47.73),
                ('2026-10-03T04:00:00.000000+00:00', 'bbb001', None, None),          # 冇座標嘅行
            ])
            self._archive(tmp, '2026-11-20', [
                ('2026-11-20T03:00:00.000000+00:00', 'bbb001', 12.35, 46.20),
                ('2026-11-20T03:00:30.000000+00:00', 'bbb001', 12.35, 46.23),
            ])
            self._archive(tmp, '2026-12-30', [                                        # through 之後：唔計
                ('2026-12-30T03:00:00.000000+00:00', 'aaa001', 12.35, 48.70),
                ('2026-12-30T03:00:30.000000+00:00', 'aaa001', 12.35, 48.73),
            ])
            with self.settings(PLANE_HISTORY={'receiver': self.RX}):
                block = self._block(tmp, through='2026-12-23')
            cache_text = (Path(tmp) / 'out' / 'range-cache.json').read_text(encoding='utf-8')
        from_rounded = year_review._haversine_km(12.35, 45.70, 12.35, 47.73)
        from_true = year_review._haversine_km(self.RX['lat'], self.RX['lon'], 12.35, 47.73)
        self.assertNotEqual(round(from_rounded), round(from_true))      # 呢個 test 分得出兩種計法
        self.assertEqual(block['farthest'], {'icao': 'aaa001', 'registration': 'JA001A', 'type': 'B738',
                                             'airline': '', 'country': '日本', 'flight': 'TST1',
                                             'date': '2026-10-03', 'km': round(from_rounded)})
        self.assertIsInstance(block['farthest']['km'], int)
        self.assertEqual(block['coverage'], {'from': '2026-10-03', 'to': '2026-11-20', 'days': 2})
        self.assertEqual([m['month'] for m in block['monthly']], ['2026-10', '2026-11'])
        self.assertTrue(all(isinstance(m['km'], int) for m in block['monthly']))
        for text in (json.dumps(block), cache_text):
            for secret in ('"lat"', '"lon"', '12.34', '45.67', 'bearing'):
                self.assertNotIn(secret, text)

    def test_冇接收機位置或者冇點就話冇(self):
        from tracking.services import year_review
        with tempfile.TemporaryDirectory() as tmp:
            self._archive(tmp, '2026-10-03', [('2026-10-03T03:00:00.000000+00:00', 'aaa001', 12.35, 47.70)])
            with self.settings(PLANE_HISTORY={}), \
                    mock.patch.object(year_review, 'range_days') as range_days:
                self.assertEqual(self._block(tmp), {'available': False, 'reason': 'no_receiver_position'})
            range_days.assert_not_called()
            with self.settings(PLANE_HISTORY={'receiver': self.RX}):
                self.assertEqual(self._block(tmp), {'available': False, 'reason': 'no_points'})   # 單獨一點

    def test_存檔逐日_cache_檔案或者圓心變咗先重讀(self):
        from tracking.services import year_review
        rows = [('2026-10-03T03:00:00.000000+00:00', 'aaa001', 12.35, 47.70),
                ('2026-10-03T03:00:30.000000+00:00', 'aaa001', 12.35, 47.73)]
        with tempfile.TemporaryDirectory() as tmp, \
                mock.patch.object(year_review, 'iter_archive_positions',
                                  wraps=year_review.iter_archive_positions) as reader:
            self._archive(tmp, '2026-10-03', rows)
            with self.settings(PLANE_HISTORY={'receiver': self.RX}):
                first = self._block(tmp)
                self.assertEqual(reader.call_count, 1)
                self.assertEqual(self._block(tmp), first)
                self.assertEqual(reader.call_count, 1)              # 冇變：唔使再讀
                self._archive(tmp, '2026-10-04', [(s.replace('10-03', '10-04'), i, la, lo) for s, i, la, lo in rows])
                self.assertEqual(self._block(tmp)['coverage']['days'], 2)
                self.assertEqual(reader.call_count, 2)              # 淨係讀新嗰日
            with self.settings(PLANE_HISTORY={'receiver': {'lat': 12.61, 'lon': 45.68}}):
                self._block(tmp)
            self.assertEqual(reader.call_count, 4)                  # 圓心唔同：全部重計


class _YearCursor:
    """`build_snapshot` 用到嘅幾條 SQL 嘅假 cursor。"""

    def __init__(self, passes_by_day, registry, prefixes=()):
        self.passes_by_day, self.registry, self.prefixes = passes_by_day, registry, list(prefixes)
        self.rows, self.executed = [], []

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def execute(self, sql, params=None):
        self.executed.append((sql, params))
        days = sorted(self.passes_by_day)
        if 'FROM aircraft_registry_cache' in sql:
            self.rows = self.registry
        elif 'FROM callsign_operators' in sql:
            self.rows = self.prefixes
        elif 'SELECT MIN(pass_date)' in sql:
            self.rows = [(days[0] if days else None,)]
        elif 'SELECT DISTINCT pass_date' in sql:
            self.rows = [(d,) for d in days if params[0] <= d <= params[1]]
        elif 'WHERE pass_date = %s' in sql:
            self.rows = self.passes_by_day[params[0]]
        elif 'GROUP BY icao' in sql:
            first = {}
            for day in days:
                for row in self.passes_by_day[day]:
                    first.setdefault(row[0], day)
            self.rows = list(first.items())
        else:
            raise AssertionError(f'未預計嘅 SQL：{sql}')

    def fetchall(self):
        return self.rows

    def fetchone(self):
        return self.rows[0]


class YearSnapshotTests(SimpleTestCase):
    REGISTRY = [('aaa001', 'JA001A', '日本', 'b738', 'Air Alpha'), ('bbb001', None, '-', None, '(unknown)')]

    def _build(self, passes_by_day, year=2026, **kwargs):
        from tracking.services import year_review
        cursor = _YearCursor(passes_by_day, self.REGISTRY, [('BBB', 'Bravo Jets')])
        connection = mock.MagicMock()
        connection.cursor.return_value = cursor
        with mock.patch.object(year_review, 'connection', connection), \
                mock.patch.object(year_review, 'range_block',
                                  return_value={'available': False, 'reason': 'no_points'}) as range_block:
            snapshot = year_review.build_snapshot(year, **kwargs)
        return snapshot, cursor, range_block

    def test_計到尋日為止_逐日一條_SQL(self):
        from datetime import date

        from tracking.services import year_review
        passes = {
            '2025-12-31': [_year_pass('aaa001', '2025-12-31T01:00:00+00:00')],
            '2026-12-22': [_year_pass('aaa001', '2026-12-22T01:00:00+00:00'),
                           _year_pass('bbb001', '2026-12-22T02:00:00+00:00', flight='BBB1')],
            '2026-12-23': [_year_pass('aaa001', '2026-12-23T01:00:00+00:00')],
            '2026-12-24': [_year_pass('aaa001', '2026-12-24T01:00:00+00:00')],     # 今日未完：唔計
        }
        snapshot, cursor, range_block = self._build(passes, today=date(2026, 12, 24))
        self.assertEqual((snapshot['version'], snapshot['year'], snapshot['final']),
                         (year_review.SNAPSHOT_VERSION, 2026, False))
        self.assertEqual(snapshot['period'], {'from': '2026-12-22', 'to': '2026-12-23', 'days': 2,
                                              'data_since': '2025-12-31', 'partial': False})
        self.assertEqual(snapshot['totals']['passes'], 3)
        # registry：機型轉大楷、佔位字當冇；bbb001 靠 callsign 歷史名
        self.assertEqual(snapshot['aircraft']['top'][0]['type'], 'B738')
        self.assertEqual({a['name'] for a in snapshot['airlines']['top']}, {'Air Alpha', 'Bravo Jets'})
        # aaa001 舊年已經見過：唔算新出現
        self.assertEqual(snapshot['months'][0]['new_aircraft'], 1)
        self.assertEqual(snapshot['range'], {'available': False, 'reason': 'no_points'})
        self.assertEqual(range_block.call_args.args[:2], (2026, '2026-12-23'))
        day_queries = [params for sql, params in cursor.executed if 'WHERE pass_date = %s' in sql]
        self.assertEqual(day_queries, [['2026-12-22'], ['2026-12-23']])
        for sql, _ in cursor.executed:
            self.assertNotIn('?', sql)
        json.dumps(snapshot)        # 寫得落 JSON

    def test_舊年計足全年_未有完整一日就冇(self):
        from datetime import date
        passes = {'2026-12-31': [_year_pass('aaa001', '2026-12-31T01:00:00+00:00')],
                  '2027-01-01': [_year_pass('aaa001', '2027-01-01T01:00:00+00:00')]}
        snapshot, _, _ = self._build(passes, today=date(2027, 1, 9), final=True)
        self.assertEqual((snapshot['period']['to'], snapshot['final']), ('2026-12-31', True))
        snapshot, cursor, _ = self._build(passes, year=2027, today=date(2027, 1, 1))
        self.assertIsNone(snapshot)
        self.assertEqual(cursor.executed, [])
        snapshot, _, _ = self._build({'2025-12-31': passes['2026-12-31']}, today=date(2026, 3, 1))
        self.assertIsNone(snapshot)         # 嗰年完全冇 pass

    @contextlib.contextmanager
    def _year_dir(self):
        from tracking.services import year_review
        with tempfile.TemporaryDirectory() as tmp, \
                mock.patch.object(year_review, 'YEAR_DIR', Path(tmp)), \
                mock.patch.dict(year_review._CACHES, clear=True):
            yield Path(tmp)

    def test_已計年份只認四位數字嘅檔(self):
        from tracking.services import year_review
        with self._year_dir() as directory:
            self.assertEqual(year_review.available_years(), [])
            for name in ('2027.json', '2026.json', 'range-cache.json', '.2026-abc.tmp', '20260.json', 'notes.txt'):
                (directory / name).write_text('{}', encoding='utf-8')
            self.assertEqual(year_review.available_years(), [2026, 2027])
        with mock.patch.object(year_review, 'YEAR_DIR', Path('/nonexistent/year-review')):
            self.assertEqual(year_review.available_years(), [])

    def test_讀檔_未計或者版本年份唔啱就係未準備好(self):
        from tracking.services import json_snapshot, year_review
        with self._year_dir() as directory:
            with self.assertRaises(year_review.SnapshotUnavailable):
                year_review.load_snapshot(2026)
            good = {'version': year_review.SNAPSHOT_VERSION, 'year': 2026, 'period': {'days': 257}}
            json_snapshot.write_json_atomic(directory / '2026.json', good)
            self.assertEqual(year_review.load_snapshot('2026'), good)
            json_snapshot.write_json_atomic(directory / '2027.json', {**good, 'version': 0, 'year': 2027})
            json_snapshot.write_json_atomic(directory / '2028.json', good)      # 入面寫嘅年份唔啱
            for year in (2027, 2028):
                with self.assertRaises(year_review.SnapshotUnavailable):
                    year_review.load_snapshot(year)

    def test_定稿之後唔再重算_force_先重算(self):
        from datetime import date

        from tracking.services import year_review

        def snapshot(year, *, today, final, archive_dir):
            return {'version': year_review.SNAPSHOT_VERSION, 'year': year, 'final': final, 'duration_seconds': 0.5,
                    'period': {'days': 257}, 'totals': {'passes': 1000}, 'range': {'available': True}}

        with self._year_dir() as directory, \
                mock.patch.object(year_review, 'build_snapshot', side_effect=snapshot) as build:
            self.assertEqual(year_review.refresh_year(2027, today=date(2026, 12, 24)),
                             {'year': 2027, 'action': 'no_data'})
            build.assert_not_called()
            running = year_review.refresh_year(2026, today=date(2026, 12, 24))
            self.assertEqual(running, {'year': 2026, 'action': 'refreshed', 'duration_seconds': 0.5, 'days': 257,
                                       'passes': 1000, 'range': 'ok'})
            self.assertIs(json.loads((directory / '2026.json').read_text())['final'], False)
            # 翌年頭七日仲係每日重算，未定稿
            self.assertEqual(year_review.refresh_year(2026, today=date(2027, 1, 7))['action'], 'refreshed')
            self.assertEqual(year_review.refresh_year(2026, today=date(2027, 1, 8))['action'], 'frozen')
            self.assertIs(year_review.load_snapshot(2026)['final'], True)
            calls = build.call_count
            self.assertEqual(year_review.refresh_year(2026, today=date(2027, 1, 9)),
                             {'year': 2026, 'action': 'skipped_final'})
            self.assertEqual(build.call_count, calls)
            self.assertEqual(year_review.refresh_year(2026, today=date(2027, 1, 9), force=True)['action'], 'frozen')
            self.assertEqual(build.call_count, calls + 1)
            self.assertEqual(sorted(p.name for p in directory.iterdir()), ['2026.json'])     # 暫存檔冇留低

    def test_冇資料唔寫檔_逐年由最早嗰年計到今年(self):
        from datetime import date

        from tracking.services import year_review
        with self._year_dir() as directory, mock.patch.object(year_review, 'build_snapshot', return_value=None):
            self.assertEqual(year_review.refresh_year(2026, today=date(2026, 12, 24)),
                             {'year': 2026, 'action': 'no_data'})
            self.assertEqual(list(directory.iterdir()), [])
        cursor = mock.MagicMock()
        cursor.fetchone.return_value = ('2025-11-03',)
        connection = mock.MagicMock()
        connection.cursor.return_value.__enter__.return_value = cursor
        with mock.patch.object(year_review, 'connection', connection), \
                mock.patch.object(year_review, 'refresh_year', side_effect=lambda year, **kw: year) as refresh:
            self.assertEqual(year_review.refresh_due_years(today=date(2027, 1, 2), force=True), [2025, 2026, 2027])
            self.assertEqual(refresh.call_args.kwargs, {'force': True, 'today': date(2027, 1, 2),
                                                        'archive_dir': None})
            cursor.fetchone.return_value = (None,)
            self.assertEqual(year_review.refresh_due_years(today=date(2027, 1, 2)), [])


class YearReviewCommandTests(SimpleTestCase):
    def test_refresh_year_review_逐年出一行_JSON(self):
        from django.core.management import call_command
        from django.core.management.base import CommandError
        from django.db import DatabaseError

        from tracking.management.commands import refresh_year_review as command
        out = StringIO()
        with mock.patch.object(command.year_review, 'refresh_due_years',
                               return_value=[{'year': 2026, 'action': 'refreshed', 'range': '冇'}]) as due, \
                mock.patch.object(command.year_review, 'refresh_year',
                                  return_value={'year': 2025, 'action': 'frozen'}) as one:
            call_command('refresh_year_review', stdout=out)
            due.assert_called_once_with(force=False, archive_dir=None)
            one.assert_not_called()
            call_command('refresh_year_review', '--year', '2025', '--force', '--archive-dir', '/tmp/a', stdout=out)
            one.assert_called_once_with(2025, force=True, archive_dir='/tmp/a')
        lines = out.getvalue().splitlines()
        self.assertEqual([json.loads(line)['year'] for line in lines], [2026, 2025])
        self.assertIn('冇', lines[0])            # 中文唔好變 \\uXXXX
        with mock.patch.object(command.year_review, 'refresh_due_years', side_effect=DatabaseError('timed out')), \
                self.assertRaises(CommandError) as ctx:
            call_command('refresh_year_review', stdout=StringIO())
        self.assertIn('年度回顧', str(ctx.exception))

    def test_daily_maintenance_有年度回顧呢步_失敗就回非零(self):
        from django.core.management import call_command
        from django.core.management.base import CommandError

        from tracking.management.commands import daily_maintenance as command
        out = StringIO()
        with mock.patch.object(command.year_review, 'refresh_due_years',
                               return_value=[{'year': 2026, 'action': 'refreshed'}]) as due:
            call_command('daily_maintenance', '--only', 'year', stdout=out)
            due.assert_called_once_with()
            call_command('daily_maintenance', '--only', 'rotate', stdout=StringIO())
            due.assert_called_once_with()           # 其他 --only 唔會掂年度回顧
        event = json.loads(out.getvalue())
        self.assertEqual((event['event'], event['year'], event['action']), ('year_review', 2026, 'refreshed'))
        out = StringIO()
        with mock.patch.object(command.year_review, 'refresh_due_years', side_effect=OSError('disk full')), \
                self.assertRaises(CommandError) as ctx:
            call_command('daily_maintenance', '--only', 'year', stdout=out)
        self.assertIn('年度回顧', str(ctx.exception))
        self.assertEqual(json.loads(out.getvalue())['event'], 'year_review_failed')
