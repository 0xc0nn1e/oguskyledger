"""流量預測（forecast/traffic.py、calendar_jp.py）同佢喺 tick 入面嘅行為。純 unittest，唔掂 DB。"""

import importlib.util
import io
import json
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from datetime import date
from pathlib import Path
from unittest import mock

from forecast import SCHEMA, calendar_jp, health, runtime, tasks, traffic
from forecast.tests import BASE, FakeConn, at, daily


def weekday(day):
    """測試用嘅日子類別：七日一個循環，同真日曆、假期無關。"""
    return day % 7


class CalendarTests(unittest.TestCase):

    def test_班期季由日期計_唔使寫死(self):
        self.assertEqual(calendar_jp.season_start(date(2026, 12, 24)), date(2026, 10, 25))
        self.assertEqual(calendar_jp.season_start(date(2026, 10, 24)), date(2026, 3, 29))
        self.assertEqual(calendar_jp.season_start(date(2027, 3, 27)), date(2026, 10, 25))
        self.assertEqual(calendar_jp.season_start(date(2027, 3, 28)), date(2027, 3, 28))
        self.assertEqual(calendar_jp.season_start(date(2027, 1, 1)), date(2026, 10, 25))
        for first in (date(2026, 3, 29), date(2026, 10, 25)):       # 換季當日已經係新一季
            self.assertEqual(calendar_jp.season_start(first), first)

    def test_冇holidays_package就當唔知(self):
        with mock.patch.dict(sys.modules, {'holidays': None}):
            self.assertIsNone(calendar_jp.is_holiday(date(2027, 1, 1)))

    @unittest.skipUnless(importlib.util.find_spec('holidays'), '要 .venv-analysis（有 holidays package）')
    def test_有package就識假期_年份由日期計(self):
        self.assertTrue(calendar_jp.is_holiday(date(2027, 1, 1)))
        self.assertTrue(calendar_jp.is_holiday(date(2031, 1, 1)))
        self.assertFalse(calendar_jp.is_holiday(date(2027, 1, 6)))

    def test_假期當星期日(self):
        monday = next(day for day in range(BASE, BASE + 7) if health.day_date(day).weekday() == 0)
        self.assertEqual(traffic.day_type(monday, is_holiday=lambda d: False), 0)
        self.assertEqual(traffic.day_type(monday, is_holiday=lambda d: None), 0)
        self.assertEqual(traffic.day_type(monday, is_holiday=lambda d: True), 6)


class ForecastTests(unittest.TestCase):

    def test_按first_seen嘅JST鐘數計(self):
        counts = traffic.hourly_counts([('A', at(BASE), at(BASE) + 60, 5), ('B', at(BASE) - 1, at(BASE) + 60, 5),
                                        ('C', at(BASE, 13, 59), at(BASE, 14, 5), 5)])
        self.assertEqual((counts[BASE][0], counts[BASE][13], counts[BASE][14]), (1, 1, 0))
        self.assertEqual(counts[BASE - 1][23], 1)

    def test_參考日_同一類_跳過壞日_最多睇返42日(self):
        hourly = {day: [0] * 24 for day in range(BASE - 60, BASE + 1)}
        refs = traffic.reference_days(BASE, hourly, set(), weekday)
        self.assertEqual(refs, [BASE - 7, BASE - 14, BASE - 21, BASE - 28])
        refs = traffic.reference_days(BASE, hourly, {BASE - 14, BASE - 21}, weekday)
        self.assertEqual(refs, [BASE - 7, BASE - 28, BASE - 35, BASE - 42])
        refs = traffic.reference_days(BASE, hourly, {BASE - 7, BASE - 14, BASE - 21}, weekday)
        self.assertEqual(refs, [BASE - 28, BASE - 35, BASE - 42])           # BASE-49 太舊
        del hourly[BASE - 28]                                               # 冇資料嘅日子唔算
        self.assertEqual(traffic.reference_days(BASE, hourly, set(), weekday)[-1], BASE - 35)

    def test_尋日未完_唔做參考(self):
        hourly = {day: [0] * 24 for day in range(BASE - 10, BASE + 1)}
        refs = traffic.reference_days(BASE, hourly, set(), lambda day: 0)
        self.assertEqual(refs, [BASE - 2, BASE - 3, BASE - 4, BASE - 5])

    def test_中位數同範圍放闊一成(self):
        hourly = {BASE - 7 * k: [value] * 24 for k, value in ((1, 10), (2, 20), (3, 30), (4, 40))}
        hours, refs = traffic.forecast_day(BASE, hourly, set(), weekday)
        self.assertEqual(len(refs), 4)
        self.assertEqual(hours[5], {'h': 5, 'forecast': 25, 'lo': 9, 'hi': 44})
        hourly[BASE - 28] = [41] * 24
        self.assertEqual(traffic.forecast_day(BASE, hourly, set(), weekday)[0][0]['hi'], 46)    # 45.1 向上取整

    def test_參考值少過兩個就冇預測(self):
        hourly = {BASE - 7: [10] * 24}
        hours, refs = traffic.forecast_day(BASE, hourly, set(), weekday)
        self.assertEqual((len(refs), hours[0]), (1, {'h': 0, 'forecast': None, 'lo': None, 'hi': None}))

    def test_斷線嗰個鐘唔做參考(self):
        hourly = {BASE - 7 * k: [100] * 24 for k in (1, 2, 3)}
        hourly[BASE - 7][16] = 0
        hours, _ = traffic.forecast_day(BASE, hourly, set(), weekday)
        self.assertEqual((hours[16]['forecast'], hours[16]['lo']), (100, 0))        # 唔遮：範圍俾斷線拉到 0
        hours, _ = traffic.forecast_day(BASE, hourly, set(), weekday, {BASE - 7: {16}})
        self.assertEqual((hours[16]['forecast'], hours[16]['lo'], hours[15]['lo']), (100, 90, 90))
        dark = {BASE - 7: {16}, BASE - 14: {16}}                                    # 淨返一個參考值：唔出
        self.assertIsNone(traffic.forecast_day(BASE, hourly, set(), weekday, dark)[0][16]['forecast'])

    def test_斷線鐘_要長過45分鐘兼遮咗嗰個鐘起碼30分鐘(self):
        self.assertEqual(traffic.dark_hours([(at(BASE, 16), at(BASE, 16, 44))]), {})
        self.assertEqual(traffic.dark_hours([(at(BASE, 16, 1), at(BASE, 17, 6))]), {BASE: {16}})
        self.assertEqual(traffic.dark_hours([(at(BASE, 16, 30), at(BASE, 17, 30))]), {BASE: {16, 17}})
        self.assertEqual(traffic.dark_hours([(at(BASE, 16, 31), at(BASE, 17, 29))]), {})
        self.assertEqual(traffic.dark_hours([(at(BASE, 23, 20), at(BASE + 1, 0, 40))]), {BASE: {23}, BASE + 1: {0}})

    def test_計分唔計冇預測同斷線嘅鐘(self):
        hours = [{'h': 0, 'forecast': 10, 'lo': 8, 'hi': 12}, {'h': 1, 'forecast': None, 'lo': None, 'hi': None},
                 {'h': 2, 'forecast': 10, 'lo': 8, 'hi': 12}, {'h': 3, 'forecast': 10, 'lo': 8, 'hi': 12}]
        self.assertEqual(traffic.score(hours, [12, 99, 0, 5]), (17, 17, 1, 3))
        self.assertEqual(traffic.score(hours, [12, 99, 0, 5], dark={2}), (7, 17, 1, 2))

    def test_每日紀錄同近28日準確度(self):
        hourly = {day: [100] * 24 for day in range(BASE - 60, BASE + 1)}
        hourly[BASE - 1] = [110] * 24
        record = traffic.log_record(BASE - 1, hourly, {BASE - 3}, weekday, {BASE - 1: {4}})
        self.assertEqual((record['date'], record['bad'], record['refs'], record['hours'], record['dark']),
                         (health.day_name(BASE - 1), False, 4, 23, [4]))
        self.assertEqual((record['abs_err'], record['actual_total'], record['inside']), (230, 2530, 23))
        self.assertTrue(traffic.log_record(BASE - 3, hourly, {BASE - 3}, weekday)['bad'])

        def row(day, err, bad=False, hours=24):
            return {'date': health.day_name(day), 'bad': bad, 'abs_err': err, 'actual_total': 1000,
                    'inside': 12, 'hours': hours}
        log = [row(BASE - 29, 900), row(BASE - 28, 100), row(BASE - 2, 500, bad=True), row(BASE - 1, 200),
               row(BASE - 5, 0, hours=0), row(BASE, 700)]
        self.assertEqual(traffic.accuracy(log, BASE), {'wape': 15.0, 'mae': 6.2, 'within_band': 0.5, 'n_days': 2})
        self.assertEqual(traffic.accuracy(log + [row(BASE - 1, 400)], BASE)['wape'], 25.0)      # 同一日以最後一行為準
        self.assertIsNone(traffic.accuracy([], BASE))


class TrafficTickTests(unittest.TestCase):

    def setUp(self):
        self.dir = Path(self.enterContext(tempfile.TemporaryDirectory()))
        # 冇 only 嗰陣會連估目的地都行：唔畀佢讀部機真嗰份設定，等佢自己跳過（佢嘅 test 喺 tests_dest.py）
        self.enterContext(mock.patch.object(runtime, 'receiver', return_value=None))

    def _tick(self, passes, now, only=None):
        with mock.patch.object(runtime, 'connect_ro', return_value=FakeConn(passes)), \
                redirect_stdout(io.StringIO()) as out:
            failed = tasks.run_tick(now=now, ml_dir=self.dir, only=only)
        self.assertEqual(failed, 0, out.getvalue())
        return [json.loads(line) for line in out.getvalue().splitlines()]

    def _doc(self):
        return json.loads((self.dir / 'traffic.json').read_text(encoding='utf-8'))

    def test_今日同聽日嘅預測_已過嘅鐘連實際數(self):
        passes = daily(720, range(BASE, BASE + 50))                 # 每個鐘 30 個新 pass，日日一樣
        self._tick(passes, at(BASE + 45, 10, 30))
        doc = self._doc()
        self.assertEqual((doc['schema'], doc['model_version'], doc['now_hour']), (SCHEMA, traffic.MODEL_VERSION, 10))
        today, tomorrow = doc['today'], doc['tomorrow']
        self.assertEqual((today['date'], tomorrow['date']), (health.day_name(BASE + 45), health.day_name(BASE + 46)))
        self.assertEqual(today['hours'][9], {'h': 9, 'forecast': 30, 'lo': 27, 'hi': 33, 'actual': 30})
        self.assertEqual(today['hours'][10]['actual'], 15)          # 未完嗰個鐘：淨係計到而家
        self.assertNotIn('actual', today['hours'][11])
        self.assertEqual([h['forecast'] for h in tomorrow['hours']], [30] * 24)
        self.assertNotIn('actual', tomorrow['hours'][0])
        # 第一次行：補返有齊結算嘅日子（結算由 60 日前開始，參考日要睇返 42 日，所以係 18 日）
        log = runtime.read_jsonl(self.dir / 'traffic-log.jsonl')
        self.assertEqual(len(log), tasks.SEED_DAYS - traffic.LOOKBACK_DAYS)
        self.assertTrue(all(r['seeded'] for r in log[:-1]))
        self.assertEqual(doc['accuracy'], {'wape': 0.0, 'mae': 0.0, 'within_band': 1.0, 'n_days': len(log)})

    def test_跨日記低尋日預測對實際(self):
        passes = daily(720, range(BASE, BASE + 50))
        self._tick(passes, at(BASE + 45, 10))
        before = len(runtime.read_jsonl(self.dir / 'traffic-log.jsonl'))
        events = self._tick(passes, at(BASE + 45, 10, 5))           # 同一日：唔使重建
        self.assertNotIn('traffic_built', [e['event'] for e in events])
        self._tick(passes, at(BASE + 46, 0, 3))
        log = runtime.read_jsonl(self.dir / 'traffic-log.jsonl')
        self.assertEqual((len(log), log[-1]['date']), (before + 1, health.day_name(BASE + 45)))
        self.assertNotIn('seeded', log[-1])
        self.assertEqual(self._doc()['today']['date'], health.day_name(BASE + 46))

    def test_尋日未結算就下一轉再記(self):
        passes = daily(720, range(BASE, BASE + 50))
        self._tick(passes, at(BASE + 45, 10))
        before = len(runtime.read_jsonl(self.dir / 'traffic-log.jsonl'))
        self._tick(passes, at(BASE + 46, 0, 3), only={'traffic'})   # health 今轉冇行：尋日未結算
        self.assertEqual(len(runtime.read_jsonl(self.dir / 'traffic-log.jsonl')), before)
        self.assertEqual(self._doc()['today']['date'], health.day_name(BASE + 46))      # 預測照出
        self._tick(passes, at(BASE + 46, 0, 8))
        log = runtime.read_jsonl(self.dir / 'traffic-log.jsonl')
        self.assertEqual((len(log), log[-1]['date']), (before + 1, health.day_name(BASE + 45)))
        events = self._tick(passes, at(BASE + 46, 0, 13))
        self.assertNotIn('traffic_built', [e['event'] for e in events])

    def test_仲未完嘅斷線都標得出(self):
        today = BASE + 45
        passes = daily(720, range(BASE, BASE + 50), keep=lambda day, t, i: day != today or t < at(today, 8))
        self._tick(passes, at(today, 10))
        hours = self._doc()['today']['hours']
        self.assertEqual([h['h'] for h in hours if h.get('dark')], [8, 9])
        self.assertEqual((hours[7]['actual'], hours[8]['actual']), (30, 0))

    def test_未有結算紀錄都出到預測(self):
        self._tick(daily(720, range(BASE, BASE + 50)), at(BASE + 45, 10), only={'traffic'})
        doc = self._doc()
        self.assertEqual(doc['today']['hours'][3]['forecast'], 30)
        self.assertIsNone(doc['accuracy'])
        self.assertEqual(runtime.read_jsonl(self.dir / 'traffic-log.jsonl'), [])

