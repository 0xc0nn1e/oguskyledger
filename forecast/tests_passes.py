"""飛過預告（forecast/passes.py）同佢喺 tick 入面嘅行為。純 unittest，唔掂 DB。"""

import io
import json
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

from forecast import SCHEMA, calendar_jp, health, passes, runtime, tasks
from forecast.tests import BASE, FakeConn, at

MIN, HOUR = health.MIN, health.HOUR
EARLY = BASE - 400      # 一個好早嘅「班期季第一日」：即係全部觀測都同季


def leg(callsign, day, hour, minute=0, length=10, samples=10, icao=None):
    """一個 pass：JST `day` 嘅 hour:minute 開始，長 `length` 分鐘。"""
    first = at(day, hour, minute)
    return (callsign, first, first + length * MIN, samples, icao)


def est(eta, half=10):
    return {'eta': eta, 'half_min': half, 'p': 1.0, 'n_obs': 28, 'cross_season': False}


class MatchRuleTests(unittest.TestCase):

    def test_前綴比對_第一條中嘅規則(self):
        rules = [('HK Express', ['HKE', 'UO']), ('全部 H', ['H'])]
        self.assertEqual(passes.match_rule('HKE890', rules), 'HK Express')
        self.assertEqual(passes.match_rule('uo123', rules), 'HK Express')       # 唔分大細楷
        self.assertEqual(passes.match_rule('HAL5', rules), '全部 H')
        self.assertIsNone(passes.match_rule('ANA1', rules))
        self.assertIsNone(passes.match_rule('XHKE1', rules))                    # 係前綴，唔係包含
        self.assertIsNone(passes.match_rule('HKE890', []))


class DailyLegsTests(unittest.TestCase):

    def test_每日每個呼號揀samples最多嗰個pass(self):
        by_day = passes.daily_legs([leg('HKE1', BASE, 9, samples=5, icao='a'),
                                    leg('HKE1', BASE, 13, samples=20, icao='b'),
                                    leg('HKE1', BASE + 1, 13, 30, icao='c'),
                                    leg('@@@@@@@@', BASE, 10, icao='d'), leg(None, BASE, 11, icao='e')])
        self.assertEqual(by_day[BASE], {'HKE1': (13 * 60 + 5, 'b', None)})
        self.assertEqual(by_day[BASE + 1], {'HKE1': (13 * 60 + 35, 'c', None)})

    def test_日子跟中間時刻(self):
        by_day = passes.daily_legs([leg('HKE1', BASE, 23, 50, length=30)])      # 23:50–00:20，中間係翌日 00:05
        self.assertEqual(dict(by_day), {BASE + 1: {'HKE1': (5, None, None)}})

    def test_前一程係同一架機之前嗰個唔同呼號嘅pass(self):
        def feeder(legs, callsign='Y1'):
            return passes.daily_legs(legs)[BASE][callsign][2]

        x, y = leg('X1', BASE, 10, icao='a'), leg('Y1', BASE, 12, icao='a')
        self.assertEqual(feeder([y, x]), 'X1')                                  # 次序唔緊要
        self.assertIsNone(feeder([x, y], 'X1'))
        self.assertIsNone(feeder([leg('X1', BASE, 10, icao='b'), y]))           # 另一架機
        self.assertIsNone(feeder([leg('X1', BASE, 10), leg('Y1', BASE, 12)]))   # 唔知係邊架機
        # 同一班俾收訊斷開做兩個 pass：前一程要再向前搵
        self.assertEqual(feeder([x, leg('Y1', BASE, 11, 30, samples=3, icao='a'), y]), 'X1')
        # 冇設呼號嘅 pass 唔算
        self.assertEqual(feeder([x, leg('@@@@@@@@', BASE, 11, icao='a'), y]), 'X1')
        # 相隔啱啱 8 小時仲算，多一分鐘就唔算
        self.assertEqual(feeder([leg('X1', BASE, 3, 50, icao='a'), y]), 'X1')
        self.assertIsNone(feeder([leg('X1', BASE, 3, 49, icao='a'), y]))


class EstimateTests(unittest.TestCase):

    def _by_day(self, times, callsign='HKE1'):
        """`times` 係 `{日: (hour, minute)}`。"""
        return passes.daily_legs([leg(callsign, day, *hm) for day, hm in times.items()])

    def test_中位數同範圍(self):
        day = BASE + 28
        times = {BASE + i: (13, 0) if i < 14 else (13, 10) if i < 21 else (12, 50) for i in range(28)}
        got = passes.estimate(day, self._by_day(times), 'HKE1', EARLY)
        self.assertEqual(got['eta'], at(day, 13, 5))
        # 離中位數 0 分鐘 14 日、10 分鐘 14 日 → MAD 5 → 2.75 × 5 向上取整
        self.assertEqual(got['half_min'], 14)
        self.assertEqual((got['p'], got['n_obs'], got['cross_season']), (1.0, 28, False))
        self.assertIsNone(passes.estimate(day, self._by_day(times), 'HKE2', EARLY))

    def test_最少半闊(self):
        got = passes.estimate(BASE + 28, self._by_day({BASE + i: (13, 0) for i in range(28)}), 'HKE1', EARLY)
        self.assertEqual(got['half_min'], passes.MIN_HALF_WIDTH)
        # MAD 嘅 2.75 倍，向上取整，最少 8 分鐘
        self.assertEqual([passes.half_width([value]) for value in (0, 2.9, 3, 4, 10)], [8, 8, 9, 11, 28])
        self.assertEqual(passes.half_width([1, 4, 100]), 11)                    # 中位數：唔受個別大偏差影響

    def test_出現率唔夠唔出預告_壞日唔計(self):
        day = BASE + 28
        nine = self._by_day({day - 1 - i: (13, 0) for i in range(9)})
        ten = self._by_day({day - 1 - i: (13, 0) for i in range(10)})
        self.assertIsNone(passes.estimate(day, nine, 'HKE1', EARLY))             # 9/14 = 64%
        self.assertEqual(passes.estimate(day, ten, 'HKE1', EARLY)['p'], 0.71)    # 10/14
        # 冇見到嗰 5 日入面有 2 日係壞日：9/12 = 75%
        self.assertEqual(passes.estimate(day, nine, 'HKE1', EARLY, skip={day - 10, day - 11})['p'], 0.75)
        self.assertIsNone(passes.estimate(day, ten, 'HKE1', EARLY, skip=set(range(day - 14, day))))
        # 啱啱七成都出：14 日入面 4 日係壞日，其餘 10 日見過 7 日
        seven = self._by_day({day - 1 - i: (13, 0) for i in range(7)})
        self.assertEqual(passes.estimate(day, seven, 'HKE1', EARLY, skip=set(range(day - 14, day - 10)))['p'], 0.7)
        # 出現率淨係睇近 14 日：之前日日見都冇用
        old = self._by_day({day - 15 - i: (13, 0) for i in range(13)})
        self.assertIsNone(passes.estimate(day, old, 'HKE1', EARLY))

    def test_同季優先_未夠5個連舊季一齊用(self):
        day = BASE + 28
        by_day = self._by_day({BASE + i: (10, 0) if i < 23 else (11, 0) for i in range(28)})
        new = passes.estimate(day, by_day, 'HKE1', day - 5)                      # 新季有 5 個觀測
        self.assertEqual((new['eta'], new['n_obs'], new['cross_season']), (at(day, 11, 5), 5, False))
        mixed = passes.estimate(day, by_day, 'HKE1', day - 4)                    # 新季得 4 個
        self.assertEqual((mixed['eta'], mixed['n_obs'], mixed['cross_season']), (at(day, 10, 5), 28, True))

    def test_全部都係同季就唔算跨季(self):
        # 近 14 日得 3 日唔係壞日，3 日都見到：觀測少過 5 個，但冇舊季嘅可以加
        day = BASE + 28
        by_day = self._by_day({day - 1 - i: (13, 0) for i in range(3)})
        got = passes.estimate(day, by_day, 'HKE1', EARLY, skip=set(range(day - 14, day - 3)))
        self.assertEqual((got['p'], got['n_obs'], got['cross_season']), (1.0, 3, False))

    def test_跨午夜唔會變正午(self):
        day = BASE + 28
        got = passes.estimate(day, self._by_day({BASE + i: (23, 50) if i % 2 else (0, 5) for i in range(28)}),
                              'HKE1', EARLY)
        self.assertEqual(got['eta'], at(day, 0, 2) + 30)                        # 23:55 同 00:10 中間
        self.assertEqual(got['half_min'], 21)                                   # MAD 7.5 分鐘

    def test_只用近28日(self):
        day = BASE + 60
        times = {day - 1 - i: (13, 0) if i < 28 else (8, 0) for i in range(45)}
        got = passes.estimate(day, self._by_day(times), 'HKE1', EARLY)
        self.assertEqual((got['eta'], got['n_obs']), (at(day, 13, 5), 28))

    def test_build_day淨係出夠出現率嘅呼號(self):
        day = BASE + 28
        legs = [leg('HKE1', day - 1 - i, 13) for i in range(14)] + [leg('UO2', day - 1 - i, 20) for i in range(9)]
        legs += [leg('ANA9', day - 20 - i, 9) for i in range(8)]                 # 近 14 日冇見過
        self.assertEqual(list(passes.build_day(day, passes.daily_legs(legs), EARLY)), ['HKE1'])


class LinksTests(unittest.TestCase):

    def _links(self, feeders, day=BASE + 28, first=None):
        """Y1 每日飛一次；`feeders` 係逐日嘅前一程呼號（None 即係嗰日冇前一程）。"""
        first = day - len(feeders) if first is None else first
        legs = []
        for i, feeder in enumerate(feeders):
            legs.append(leg('Y1', first + i, 12, icao=f'ac{i}'))
            if feeder:
                legs.append(leg(feeder, first + i, 10, icao=f'ac{i}'))
        return passes.build_links(day, passes.daily_legs(legs))

    def test_佔六成先算(self):
        self.assertEqual(self._links(['X1'] * 12 + ['Z1'] * 8), {'Y1': 'X1'})           # 12/20 = 60%
        self.assertEqual(self._links(['X1'] * 13 + ['Z1'] * 9), {})                     # 13/22 = 59%
        self.assertEqual(self._links(['X1'] * 13 + [None] * 9), {})                     # 冇前一程嘅日子都計落分母
        self.assertEqual(self._links(['X1'] * 3 + ['Z1'] * 2), {'Y1': 'X1'})            # 3/5

    def test_最少見過5日(self):
        self.assertEqual(self._links(['X1'] * 4), {})
        self.assertEqual(self._links(['X1'] * 5), {'Y1': 'X1'})

    def test_淨係用目標日之前28日(self):
        day = BASE + 40
        self.assertEqual(self._links(['X1'] * 10, day=day, first=day - 38), {})         # 全部舊過 28 日
        self.assertEqual(self._links(['X1'] * 10, day=day, first=day - 33), {'Y1': 'X1'})   # 有 5 日喺 28 日內
        self.assertEqual(self._links(['X1'] * 10, day=day, first=day - 4), {})          # 目標日同之後嘅唔計
        self.assertEqual(self._links(['X1'] * 5, day=day, first=day - 29), {})          # 28 日內得 4 日
        self.assertEqual(self._links(['X1'] * 5, day=day, first=day - 28), {'Y1': 'X1'})


class MatchTests(unittest.TestCase):

    ETA = at(BASE, 13)

    def _index(self, *offsets_min):
        """HKE1 嘅 pass，中間時刻係 ETA 加減咁多分鐘（每個長 10 分鐘）。"""
        return passes.index_passes([('HKE1', self.ETA + off * MIN - 5 * MIN, self.ETA + off * MIN + 5 * MIN, 10, f'a{off}')
                                    for off in offsets_min])

    def test_配對窗同揀最近嗰個(self):
        self.assertIsNone(passes.match(self.ETA, 'HKE1', self._index(-121, 181)))
        self.assertEqual(passes.match(self.ETA, 'HKE1', self._index(-121, -120))[2], 'a-120')
        self.assertEqual(passes.match(self.ETA, 'HKE1', self._index(180, 181))[2], 'a180')
        self.assertEqual(passes.match(self.ETA, 'HKE1', self._index(-120, 100, 170))[2], 'a100')
        self.assertIsNone(passes.match(self.ETA, 'HKE2', self._index(0)))
        mid, last, icao = passes.match(self.ETA, 'HKE1', self._index(7))
        self.assertEqual((mid, last, icao), (self.ETA + 7 * MIN, self.ETA + 12 * MIN, 'a7'))

    def test_三種狀態(self):
        late = self.ETA + 10 * MIN
        self.assertEqual(passes.status(self.ETA, 10, 'HKE1', self._index(), late), ('upcoming', None))
        self.assertEqual(passes.status(self.ETA, 10, 'HKE1', self._index(), late + 1), ('overdue', None))
        self.assertEqual(passes.status(self.ETA, 10, 'HKE1', self._index(4), self.ETA - HOUR),
                         ('seen', self.ETA + 4 * MIN))
        self.assertEqual(passes.status(self.ETA, 10, 'HKE1', self._index(4), late + HOUR)[0], 'seen')

    def test_預計範圍撞正斷線(self):
        lo, hi = self.ETA - 10 * MIN, self.ETA + 10 * MIN
        self.assertTrue(passes.is_dark(self.ETA, 10, [(lo - 40 * MIN, lo + 5 * MIN)]))      # 45 分鐘，掂到範圍
        self.assertFalse(passes.is_dark(self.ETA, 10, [(lo - 39 * MIN, lo + 5 * MIN)]))     # 44 分鐘：太短
        self.assertFalse(passes.is_dark(self.ETA, 10, [(lo - HOUR, lo)]))                   # 啱啱喺範圍前完
        self.assertFalse(passes.is_dark(self.ETA, 10, [(hi, hi + HOUR)]))                   # 啱啱喺範圍後開始
        self.assertTrue(passes.is_dark(self.ETA, 10, [(hi - 1, hi + HOUR)]))
        self.assertFalse(passes.is_dark(self.ETA, 10, []))


class AdjustTests(unittest.TestCase):

    DAY = BASE + 30
    X_ETA, Y_ETA = at(DAY, 10, 5), at(DAY, 12, 5)

    def _adjust(self, x_legs, links=None, estimates=None, y_eta=None):
        y = est(self.Y_ETA if y_eta is None else y_eta)
        estimates = [{'X1': est(self.X_ETA), 'Y1': y}] if estimates is None else estimates
        return passes.adjust('Y1', y, {'Y1': 'X1'} if links is None else links, estimates,
                             passes.index_passes(x_legs))

    def test_前一程遲咗_預計時刻跟住郁(self):
        late = [leg('X1', self.DAY, 10, 20, icao='a')]                           # 中間 10:25，遲 20 分鐘
        eta, feeder = self._adjust(late)
        self.assertEqual(eta, self.Y_ETA + 12 * MIN)                            # 0.6 × 20
        self.assertEqual(feeder, {'callsign': 'X1', 'dev_min': 20, 'icao': 'a'})
        eta, feeder = self._adjust([leg('X1', self.DAY, 9, 50, icao='a')])      # 早 10 分鐘
        self.assertEqual((eta, feeder['dev_min']), (self.Y_ETA - 6 * MIN, -10))
        eta, feeder = self._adjust([leg('X1', self.DAY, 10, 0, icao='a')])      # 準時都算有前一程
        self.assertEqual((eta, feeder['dev_min']), (self.Y_ETA, 0))

    def test_冇得調整就照原本(self):
        late = [leg('X1', self.DAY, 10, 20, icao='a')]
        for label, kwargs in (('冇前一程', {'links': {}}), ('前一程冇預告', {'estimates': [{}]}),
                              ('前一程未見', {'x_legs': []})):
            with self.subTest(label):
                self.assertEqual(self._adjust(**{'x_legs': late, **kwargs}), (self.Y_ETA, None))

    def test_前一程要喺預計時刻前30分鐘飛完(self):
        limit = self.Y_ETA - 30 * MIN                                           # 11:35
        ends_at = [('X1', limit - 20 * MIN, limit, 10, 'a')]                    # 中間 11:25
        self.assertEqual(self._adjust(ends_at)[1]['dev_min'], 80)
        self.assertEqual(self._adjust([('X1', limit - 20 * MIN, limit + 1, 10, 'a')]), (self.Y_ETA, None))

    def test_前一程差多過90分鐘當唔規則(self):
        y_eta = at(self.DAY, 15, 5)
        at_90 = [('X1', self.X_ETA + 90 * MIN, self.X_ETA + 90 * MIN, 1, 'a')]
        self.assertEqual(self._adjust(at_90, y_eta=y_eta)[0], y_eta + 54 * MIN)
        over = [('X1', self.X_ETA + 91 * MIN, self.X_ETA + 91 * MIN, 1, 'a')]
        self.assertEqual(self._adjust(over, y_eta=y_eta), (y_eta, None))
        early = [('X1', self.X_ETA - 91 * MIN, self.X_ETA - 91 * MIN, 1, 'a')]
        self.assertEqual(self._adjust(early, y_eta=y_eta), (y_eta, None))

    def test_用呢班之前最近嗰個前一程預計時刻(self):
        late = [leg('X1', self.DAY, 10, 20, icao='a')]
        span = passes.LINK_SPAN
        # 前一程預計時刻早過 9 小時：係另一日嗰班，唔用
        old_eta = self.Y_ETA - span - 1
        near_old = [('X1', old_eta + 15 * MIN, old_eta + 25 * MIN, 10, 'a')]     # 嗰班遲咗 20 分鐘
        too_old = [{'X1': est(old_eta)}, {'Y1': est(self.Y_ETA)}]
        self.assertEqual(self._adjust(near_old, estimates=too_old), (self.Y_ETA, None))
        # 啱啱 9 小時仲用；遲過呢班嘅唔用
        y_eta = self.X_ETA + span
        days = [{'X1': est(self.X_ETA)}, {'X1': est(self.X_ETA + 24 * HOUR), 'Y1': est(y_eta)}]
        self.assertEqual(self._adjust(late, estimates=days, y_eta=y_eta)[1]['dev_min'], 20)
        # 前一程嘅預計時刻同呢班一樣：唔係「之前」，唔用
        same = [{'X1': est(self.Y_ETA), 'Y1': est(self.Y_ETA)}]
        early = [('X1', self.Y_ETA - 65 * MIN, self.Y_ETA - 55 * MIN, 10, 'a')]
        self.assertEqual(self._adjust(early, estimates=same), (self.Y_ETA, None))
        # 兩日都合資格：用最遲嗰個（尋日夜晚嗰班同今朝嗰班）
        days = [{'X1': est(self.X_ETA - 3 * HOUR)}, {'X1': est(self.X_ETA), 'Y1': est(self.Y_ETA)}]
        self.assertEqual(self._adjust(late, estimates=days)[1]['dev_min'], 20)
        # 跨午夜：呢班喺今日凌晨，前一程喺尋晚
        y_eta = at(self.DAY, 0, 30)
        x_eta = at(self.DAY - 1, 22, 30)
        days = [{'X1': est(x_eta)}, {'X1': est(x_eta + 24 * HOUR), 'Y1': est(y_eta)}]
        eta, feeder = self._adjust([leg('X1', self.DAY - 1, 22, 35, icao='a')], estimates=days, y_eta=y_eta)
        self.assertEqual((eta, feeder['dev_min']), (y_eta + 6 * MIN, 10))


class LogTests(unittest.TestCase):

    ETA = at(BASE + 30, 13, 5)

    def _record(self, legs, dark=False, eta=None, feeder=None):
        return passes.log_record(BASE + 30, 'HKE1', est(self.ETA), self.ETA if eta is None else eta, feeder,
                                 passes.index_passes(legs), dark)

    def test_預測對實際(self):
        inside = self._record([leg('HKE1', BASE + 30, 13, 10)])                 # 中間 13:15：遲 10 分鐘
        self.assertEqual(inside, {'date': health.day_name(BASE + 30), 'callsign': 'HKE1', 'eta': self.ETA,
                                  'half_min': 10, 'p': 1.0, 'n_obs': 28, 'feeder': None, 'feeder_dev_min': None,
                                  'actual': at(BASE + 30, 13, 15), 'err_min': 10.0, 'inside': True, 'dark': False})
        outside = self._record([leg('HKE1', BASE + 30, 12, 49)])                # 早 11 分鐘
        self.assertEqual((outside['err_min'], outside['inside']), (-11.0, False))
        missing = self._record([], dark=True)
        self.assertEqual((missing['actual'], missing['err_min'], missing['inside'], missing['dark']),
                         (None, None, False, True))
        # 有調整：誤差對返調整後嘅時刻計
        moved = self._record([leg('HKE1', BASE + 30, 13, 10)], eta=self.ETA + 12 * MIN,
                             feeder={'callsign': 'X1', 'dev_min': 20, 'icao': 'a'})
        self.assertEqual((moved['eta'], moved['err_min'], moved['feeder'], moved['feeder_dev_min']),
                         (self.ETA + 12 * MIN, -2.0, 'X1', 20))
        # 有冇出現都係對返調整後嘅時刻睇（之後 3 小時內）
        late = self._record([leg('HKE1', BASE + 30, 16, 5)], eta=self.ETA + 12 * MIN,
                            feeder={'callsign': 'X1', 'dev_min': 20, 'icao': 'a'})
        self.assertEqual((late['actual'], late['err_min']), (at(BASE + 30, 16, 10), 173.0))

    def test_準確度(self):
        today = BASE + 40

        def record(day, callsign='HKE1', err=0.0, **extra):
            return {'date': health.day_name(day), 'callsign': callsign, 'err_min': err,
                    'inside': err is not None and abs(err) <= 10, **extra}

        log = [record(today - 1, err=4.0), record(today - 2, err=-12.0), record(today - 3, err=None),
               record(today - 4, err=120.0),                                    # 唔規則：唔計平均差，但計「唔喺範圍內」
               record(today - 5, err=3.0, dark=True),                           # 撞正斷線：唔計
               record(today - 6, err=50.0), record(today - 6, err=6.0),         # 同一日兩行：用後嗰行
               record(today - 7, err=90.0),                                     # 啱啱 90 分鐘仲計平均差
               record(today - 28, 'UO2', err=2.0),
               record(today - 29, 'UO2', err=80.0), record(today, err=80.0),    # 窗外
               {'date': 'x', 'callsign': 'HKE1'}, {'callsign': 'HKE1'}]         # 壞行
        got = passes.accuracy(log, today)
        self.assertEqual({key: got[key] for key in ('n', 'shown', 'mae_min', 'within_band', 'no_show')},
                         {'n': 7, 'shown': 6, 'mae_min': 22.8, 'within_band': 0.5, 'no_show': 0.143})
        self.assertEqual(got['by_callsign']['UO2'],
                         {'n': 1, 'shown': 1, 'mae_min': 2.0, 'within_band': 1.0, 'no_show': 0.0})
        self.assertEqual(list(got['by_callsign']), ['HKE1', 'UO2'])
        self.assertEqual(passes.accuracy(log, today, {'UO2'})['n'], 1)
        self.assertIsNone(passes.accuracy(log, today, set()))
        self.assertIsNone(passes.accuracy([], today))
        none = passes.accuracy([record(today - 1, err=None)], today)
        self.assertEqual((none['mae_min'], none['within_band'], none['no_show']), (None, None, 1.0))


RULES = [('HK Express', 'HKE, uo')]
ROUTES = {'HKE1': ('Alpha (AAA)', 'Bravo (BBB)')}


def world(days, skip=(), shift=None, quiet=()):
    """合成資料。每日：HKE1 13:00、UO2 20:00、UO3 23:50、ANA9 12:00（各 10 分鐘），
    另加成日每半個鐘一班嘅 BGxx（長 20 分鐘，等成日都有 pass 覆蓋）。

    `skip` 係冇飛嘅（呼號, 日）；`shift` 係 `{(呼號, 日): 遲幾多分鐘}`；`quiet` 係冇 BG 嘅（日, 鐘）。
    """
    shift = shift or {}
    legs = []
    for day in days:
        for callsign, hour, minute in (('HKE1', 13, 0), ('UO2', 20, 0), ('UO3', 23, 50), ('ANA9', 12, 0)):
            if (callsign, day) not in skip:
                legs.append(leg(callsign, day, hour, minute + shift.get((callsign, day), 0), icao=callsign.lower()))
        for slot in range(48):
            if (day, slot // 2) not in quiet:
                legs.append(leg(f'BG{slot:02d}', day, slot // 2, slot % 2 * 30, length=20))
    return legs


class PassesTickTests(unittest.TestCase):

    TODAY = BASE + 39

    def setUp(self):
        self.dir = Path(self.enterContext(tempfile.TemporaryDirectory()))

    def _tick(self, conn, now):
        with mock.patch.object(runtime, 'connect_ro', return_value=conn), redirect_stdout(io.StringIO()) as out:
            failed = tasks.run_tick(now=now, ml_dir=self.dir, only={'passes'})
        self.assertEqual(failed, 0, out.getvalue())
        return [json.loads(line) for line in out.getvalue().splitlines()]

    def _doc(self):
        return json.loads((self.dir / 'pass-forecast.json').read_text(encoding='utf-8'))

    def _items(self):
        return {item['callsign']: item for item in self._doc()['items']}

    def _conn(self, **kwargs):
        return FakeConn(world(range(BASE, BASE + 42), **kwargs), rules=RULES, routes=ROUTES)

    def test_預告清單同紀錄(self):
        today = self.TODAY
        now = at(today, 10)
        events = self._tick(self._conn(), now)
        self.assertEqual([e['event'] for e in events], ['passes_built', 'tick'])
        self.assertEqual((events[0]['day'], events[0]['logged_days'], events[0]['links']),
                         (health.day_name(today), 27, 0))
        self.assertEqual(events[1]['passes'], {'items': 3, 'regulars_next': 7})
        doc = self._doc()
        self.assertEqual({key: value for key, value in doc.items() if key not in ('items', 'accuracy_28d')}, {
            'schema': SCHEMA, 'generated_at': runtime.iso(now), 'model_version': passes.MODEL_VERSION,
            'method': passes.METHOD, 'fallback': False, 'fallback_reason': None,
            'season_start': calendar_jp.season_start(health.day_date(today)).isoformat(),
            'recent_h': 3, 'horizon_h': 20, 'next_hours': 3,
            'regulars_next': 7,                                 # 10:00 之後 3 小時：BG 6 班、ANA9（12:05）
            'rules': ['HK Express']})
        # 清單由 3 小時前到 20 小時後，按時間排：尋日嗰幾班已經過咗 3 小時，聽日 13:05 嘅 HKE1 仲有 27 小時
        self.assertEqual([(item['callsign'], item['eta']) for item in doc['items']],
                         [('HKE1', runtime.iso(at(today, 13, 5))), ('UO2', runtime.iso(at(today, 20, 5))),
                          ('UO3', runtime.iso(at(today, 23, 55)))])
        season = health.day_from_name(doc['season_start'])
        eta = at(today, 13, 5)
        self.assertEqual(doc['items'][0], {
            'callsign': 'HKE1', 'rule_label': 'HK Express', 'eta': runtime.iso(eta),
            'eta_lo': runtime.iso(eta - 8 * MIN), 'eta_hi': runtime.iso(eta + 8 * MIN), 'half_width_min': 8,
            'p': 1.0, 'n_obs': min(28, today - season), 'cross_season': False,
            'adjusted': False, 'feeder': None, 'icao_expected': None, 'status': 'upcoming', 'seen_at': None,
            'dark': False, 'from': 'Alpha (AAA)', 'to': 'Bravo (BBB)'})
        self.assertEqual((doc['items'][1]['from'], doc['items'][1]['to']), (None, None))    # 班次表冇呢個呼號
        # 預測對實際：補返近 28 日，到前日為止；前日之前嗰啲標明係事後補
        log = runtime.read_jsonl(self.dir / 'pass-log.jsonl')
        self.assertEqual(len(log), 27 * 3)
        self.assertEqual({r['date'] for r in log}, {health.day_name(d) for d in range(today - 28, today - 1)})
        self.assertEqual([r.get('seeded') for r in log if r['date'] == health.day_name(today - 2)], [None] * 3)
        self.assertTrue(all(r['seeded'] for r in log if r['date'] < health.day_name(today - 2)))
        self.assertEqual({(r['err_min'], r['inside'], r['dark']) for r in log}, {(0.0, True, False)})
        first = log[0]
        self.assertEqual((first['callsign'], first['eta'], first['actual']),
                         ('HKE1', runtime.iso(at(today - 28, 13, 5)), runtime.iso(at(today - 28, 13, 5))))
        self.assertEqual({key: doc['accuracy_28d'][key] for key in ('n', 'shown', 'mae_min', 'within_band', 'no_show')},
                         {'n': 81, 'shown': 81, 'mae_min': 0.0, 'within_band': 1.0, 'no_show': 0.0})
        self.assertEqual(list(doc['accuracy_28d']['by_callsign']), ['HKE1', 'UO2', 'UO3'])
        base = json.loads((self.dir / 'pass-base.json').read_text(encoding='utf-8'))
        self.assertEqual(sorted(base['days']), [health.day_name(d) for d in (today - 1, today, today + 1)])
        self.assertEqual(base['logged_through'], health.day_name(today - 2))
        self.assertIn('ANA9', base['days'][health.day_name(today)])             # 全部常客都計，只係清單唔列
        # 輸出冇任何位置
        self.assertFalse({'lat', 'lon', 'x', 'y'} & set(json.dumps(doc).replace('"', ' ').split()))

    def test_已飛過_過咗範圍未見_跨午夜(self):
        today = self.TODAY
        conn = self._conn(skip={('UO2', today)})
        self._tick(conn, at(today, 12, 59))
        self.assertEqual(self._items()['HKE1']['status'], 'upcoming')
        events = self._tick(conn, at(today, 13, 20))
        self.assertEqual([e['event'] for e in events], ['tick'])                # 同一日唔使重建
        hke = self._items()['HKE1']
        self.assertEqual((hke['status'], hke['seen_at'], hke['dark']), ('seen', runtime.iso(at(today, 13, 5)), False))
        # 清單列到 20 小時後：聽日 13:05 嗰班 17:05 先出現（今日嗰班已經過咗 3 小時）
        self._tick(conn, at(today, 17, 4))
        self.assertNotIn('HKE1', self._items())
        self._tick(conn, at(today, 17, 5))
        self.assertEqual(self._items()['HKE1']['eta'], runtime.iso(at(today + 1, 13, 5)))
        # UO2 今日冇飛：範圍（20:05 ± 8）過咗先變「未見」
        self._tick(conn, at(today, 20, 13))
        self.assertEqual(self._items()['UO2']['status'], 'upcoming')
        self._tick(conn, at(today, 20, 14))
        uo2 = self._items()['UO2']
        self.assertEqual((uo2['status'], uo2['seen_at'], uo2['dark']), ('overdue', None, False))
        self._tick(conn, at(today, 23, 5))                                      # 啱啱 3 小時仲列
        self.assertIn('UO2', self._items())
        self._tick(conn, at(today, 23, 6))                                      # 過咗 3 小時就唔再列
        self.assertNotIn('UO2', self._items())
        # 翌日 00:30：尋晚 23:55 嗰班仲喺清單，已飛過
        events = self._tick(conn, at(today + 1, 0, 30))
        self.assertEqual([e['event'] for e in events], ['passes_built', 'tick'])
        uo3 = self._doc()['items'][0]
        self.assertEqual((uo3['callsign'], uo3['eta'], uo3['status'], uo3['seen_at']),
                         ('UO3', runtime.iso(at(today, 23, 55)), 'seen', runtime.iso(at(today, 23, 55))))

    def test_飛緊嘅pass截到而家(self):
        today = self.TODAY
        self._tick(self._conn(), at(today, 13, 6))                              # 13:00 開始，而家 13:06：中間 13:03
        hke = self._items()['HKE1']
        self.assertEqual((hke['status'], hke['seen_at']), ('seen', runtime.iso(at(today, 13, 3))))

    def test_斷線期間未見唔當遲(self):
        today = self.TODAY
        # 12:00 至 14:00 完全冇 pass，HKE1 亦冇見到
        conn = self._conn(skip={('HKE1', today), ('ANA9', today)}, quiet={(today, 12), (today, 13)})
        self._tick(conn, at(today, 12, 40))                                     # 斷咗 50 分鐘，但未去到預計範圍
        self.assertEqual((self._items()['HKE1']['status'], self._items()['HKE1']['dark']), ('upcoming', False))
        self._tick(conn, at(today, 13, 20))                                     # 斷咗 90 分鐘，仲未返
        self.assertEqual((self._items()['HKE1']['status'], self._items()['HKE1']['dark']), ('overdue', True))
        self._tick(conn, at(today, 15))                                         # 返咗：嗰段斷線仲係蓋住預計範圍
        self.assertEqual((self._items()['HKE1']['status'], self._items()['HKE1']['dark']), ('overdue', True))
        self.assertFalse(self._items()['UO2']['dark'])
        # 見到咗嘅班次唔會標斷線，就算預計範圍掂到斷線
        seen = self._conn(skip={('ANA9', today)}, quiet={(today, 12), (today, 13)})
        self._tick(seen, at(today, 15))
        self.assertEqual((self._items()['HKE1']['status'], self._items()['HKE1']['dark']), ('seen', False))

    def test_仲未完嘅斷線要夠45分鐘先算(self):
        today = self.TODAY
        conn = self._conn(skip={('HKE1', today), ('ANA9', today)}, quiet={(today, 12), (today, 13)})
        conn.rules = [('全日空', 'ANA')]
        self._tick(conn, at(today, 12, 34))                                     # 最後一個 pass 11:50 完：44 分鐘
        self.assertEqual((self._items()['ANA9']['status'], self._items()['ANA9']['dark']), ('overdue', False))
        self._tick(conn, at(today, 12, 35))
        self.assertEqual((self._items()['ANA9']['status'], self._items()['ANA9']['dark']), ('overdue', True))

    def test_舊日子撞正斷線嘅紀錄唔計準確度(self):
        today = self.TODAY
        gone = today - 5
        conn = self._conn(skip={('HKE1', gone), ('ANA9', gone)}, quiet={(gone, 12), (gone, 13)})
        self._tick(conn, at(today, 10))
        log = runtime.read_jsonl(self.dir / 'pass-log.jsonl')
        self.assertEqual([(r['callsign'], r['date'], r['actual'], r['inside']) for r in log if r['dark']],
                         [('HKE1', health.day_name(gone), None, False)])
        acc = self._doc()['accuracy_28d']
        self.assertEqual((acc['n'], acc['no_show'], acc['by_callsign']['HKE1']['n']), (80, 0.0, 26))

    def test_跨日加一日紀錄_唔重複(self):
        today = self.TODAY
        conn = self._conn(shift={('HKE1', today - 1): 30})                      # 尋日 HKE1 遲 30 分鐘
        self._tick(conn, at(today, 10))
        self.assertEqual(len(runtime.read_jsonl(self.dir / 'pass-log.jsonl')), 81)
        self._tick(conn, at(today, 10, 5))
        self.assertEqual(len(runtime.read_jsonl(self.dir / 'pass-log.jsonl')), 81)
        events = self._tick(conn, at(today + 1, 0, 3))
        self.assertEqual((events[0]['event'], events[0]['logged_days']), ('passes_built', 1))
        log = runtime.read_jsonl(self.dir / 'pass-log.jsonl')
        self.assertEqual(len(log), 84)
        hke = [r for r in log if r['date'] == health.day_name(today - 1) and r['callsign'] == 'HKE1'][0]
        self.assertEqual((hke['err_min'], hke['inside'], hke.get('seeded')), (30.0, False, None))
        self.assertEqual(self._doc()['accuracy_28d']['by_callsign']['HKE1']['within_band'], round(26 / 27, 3))
        # job 停咗兩日再返嚟：一次過補返，日子唔重複
        events = self._tick(conn, at(today + 3, 9))
        self.assertEqual(events[0]['logged_days'], 2)
        dates = [r['date'] for r in runtime.read_jsonl(self.dir / 'pass-log.jsonl') if r['callsign'] == 'HKE1']
        self.assertEqual(len(dates), len(set(dates)))
        self.assertEqual(max(dates), health.day_name(today + 1))

    def test_第一次補紀錄_每日都有齊之前28日資料(self):
        today = self.TODAY
        conn = FakeConn(world(range(BASE - 20, BASE + 42)), rules=RULES)
        # 紀錄檔有一行好舊嘅（job 停咗好耐）：都係淨補近 28 日
        runtime.append_jsonl(self.dir / 'pass-log.jsonl', {'date': health.day_name(today - 40), 'callsign': 'HKE1'})
        events = self._tick(conn, at(today, 10))
        self.assertEqual(events[0]['logged_days'], 27)
        log = runtime.read_jsonl(self.dir / 'pass-log.jsonl')[1:]
        self.assertEqual(log[0]['date'], health.day_name(today - 28))
        self.assertEqual({r['n_obs'] for r in log if r['date'] == health.day_name(today - 28)}, {28})

    def test_冇規則就乜都唔列_改規則即刻生效(self):
        today = self.TODAY
        conn = self._conn()
        conn.rules = []
        events = self._tick(conn, at(today, 10))
        self.assertEqual(events[0]['logged_days'], 27)
        doc = self._doc()
        self.assertEqual((doc['items'], doc['rules'], doc['accuracy_28d'], doc['regulars_next']), ([], [], None, 7))
        self.assertFalse((self.dir / 'pass-log.jsonl').exists())
        conn.rules = [('停用咗值', ' , '), ('全日空', 'ANA')]                    # 冇值嘅規則唔算
        events = self._tick(conn, at(today, 10, 5))
        self.assertEqual([e['event'] for e in events], ['tick'])
        doc = self._doc()
        self.assertEqual(([item['callsign'] for item in doc['items']], doc['rules']), (['ANA9'], ['全日空']))
        self.assertEqual(doc['items'][0]['rule_label'], '全日空')
        # 新規則由加嗰日起先記，唔補舊日子
        events = self._tick(conn, at(today + 1, 0, 3))
        self.assertEqual(events[0]['logged_days'], 1)
        log = runtime.read_jsonl(self.dir / 'pass-log.jsonl')
        self.assertEqual([(r['callsign'], r['date'], r.get('seeded')) for r in log],
                         [('ANA9', health.day_name(today - 1), None)])

    def test_準確度淨係計而家有規則嘅班次(self):
        today = self.TODAY
        conn = self._conn()
        self._tick(conn, at(today, 10))
        conn.rules = [('全日空', 'ANA')]
        events = self._tick(conn, at(today + 1, 0, 3))
        self.assertEqual(events[0]['accuracy'], {'n': 1, 'mae_min': 0.0, 'within_band': 1.0, 'no_show': 0.0})
        self.assertEqual(list(self._doc()['accuracy_28d']['by_callsign']), ['ANA9'])

    def test_前一程遲咗_預告跟住郁_紀錄一樣(self):
        today = self.TODAY
        legs = world(range(BASE, BASE + 42))
        for day in range(BASE, BASE + 42):
            late = {today: 20, today - 5: 30}.get(day, 0)                       # 今日同五日前，前一程遲咗
            legs.append(leg('JAL9', day, 10, late, icao='j1'))
            if day != today:                                                    # 今日嗰班未見
                legs.append(leg('JAL2', day, 12, 18 if day == today - 5 else 0, icao='j1'))
            if day >= today - 4:                    # 新嘅一對：連今日先夠 5 日，但今日嗰日唔可以計
                legs.append(leg('XA1', day, 14, icao='x1'))
                legs.append(leg('XB2', day, 16, icao='x1'))
        conn = FakeConn(legs, rules=[('日航', 'JAL')])
        events = self._tick(conn, at(today, 11))
        self.assertEqual(events[0]['links'], 1)
        items = self._items()
        self.assertEqual(list(items), ['JAL9', 'JAL2'])                         # 按預計時間排，唔係按呼號
        self.assertEqual((items['JAL9']['status'], items['JAL9']['seen_at'], items['JAL9']['adjusted']),
                         ('seen', runtime.iso(at(today, 10, 25)), False))
        jal2 = items['JAL2']
        eta = at(today, 12, 17)                                                 # 12:05 + 0.6 × 20
        self.assertEqual((jal2['eta'], jal2['eta_lo'], jal2['eta_hi'], jal2['adjusted'], jal2['feeder'],
                          jal2['icao_expected'], jal2['status']),
                         (runtime.iso(eta), runtime.iso(eta - 8 * MIN), runtime.iso(eta + 8 * MIN), True,
                          {'callsign': 'JAL9', 'dev_min': 20}, 'j1', 'upcoming'))
        # 五日前嗰次：紀錄入面係調整後嘅預計時刻（12:05 + 18）對實際（12:23）
        log = runtime.read_jsonl(self.dir / 'pass-log.jsonl')
        record = [r for r in log if r['date'] == health.day_name(today - 5) and r['callsign'] == 'JAL2'][0]
        self.assertEqual((record['eta'], record['feeder'], record['feeder_dev_min'], record['err_min'], record['inside']),
                         (runtime.iso(at(today - 5, 12, 23)), 'JAL9', 30, 0.0, True))
        # 前一程未飛完之前係未調整嘅
        self._tick(conn, at(today, 10, 15))
        self.assertEqual((self._items()['JAL2']['eta'], self._items()['JAL2']['adjusted']),
                         (runtime.iso(at(today, 12, 5)), False))
        # 「過咗範圍都未見」都係跟調整後嘅時刻：12:17 ± 8
        self._tick(conn, at(today, 12, 25))
        self.assertEqual(self._items()['JAL2']['status'], 'upcoming')
        self._tick(conn, at(today, 12, 26))
        self.assertEqual(self._items()['JAL2']['status'], 'overdue')

    def test_聽日嗰份唔將未過完嘅今日當冇出現(self):
        today = self.TODAY
        # 今日之前 13 日入面見過 10 日；今日（未有資料）唔計 → 10/13
        skip = {('HKE1', today - 1 - i) for i in (2, 5, 9)} | {('HKE1', today), ('HKE1', today + 1)}
        self._tick(self._conn(skip=skip), at(today, 0, 3))
        base = json.loads((self.dir / 'pass-base.json').read_text(encoding='utf-8'))
        self.assertEqual(base['days'][health.day_name(today + 1)]['HKE1'][2], 0.77)
        self.assertEqual(base['days'][health.day_name(today)]['HKE1'][2], 0.79)             # 11/14

    def test_壞日唔計出現率_嗰日嘅紀錄標明(self):
        today = self.TODAY
        bad = [health.day_name(today - 4), health.day_name(today - 7)]
        (self.dir / 'days.jsonl').write_text(
            ''.join(json.dumps({'date': name, 'bad': True}) + '\n' for name in bad), encoding='utf-8')
        skip = {('HKE1', today - 1 - i) for i in (1, 3, 6, 8, 10)}              # 14 日入面 5 日冇見，其中兩日係壞日
        self._tick(self._conn(skip=skip), at(today, 10))
        self.assertEqual(self._items()['HKE1']['p'], 0.75)                      # 9/12；唔跳壞日就係 9/14，冇預告
        log = runtime.read_jsonl(self.dir / 'pass-log.jsonl')
        self.assertEqual({r['dark'] for r in log if r['date'] in bad}, {True})
        self.assertEqual({r['dark'] for r in log if r['date'] not in bad}, {False})


if __name__ == '__main__':
    unittest.main()
