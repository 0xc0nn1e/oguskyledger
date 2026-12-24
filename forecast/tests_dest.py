"""估目的地（`forecast/dest.py` 同 tick 嘅 dest 工作）嘅 test：純 unittest，唔掂 DB、唔掂 Django。

位置、機場、航線全部係假嘅：接收機擺喺 RX，機場按想要嘅幾何擺位，機場碼只係借個前綴嚟分區。
"""

import io
import json
import math
import tempfile
import unittest
import zlib
from contextlib import redirect_stdout
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

from forecast import SCHEMA, dest, health, runtime, tasks
from src import vrs_routes

MIN, HOUR, DAY = health.MIN, health.HOUR, health.DAY
BASE = 20000
RX = (12.3456, 23.4567)         # 假嘅接收機位置；任何輸出都唔可以見到呢兩個數
EAST = math.cos(math.radians(RX[0])) * 111.320

AIRPORTS = {
    'VHXA': (RX[0] + 10, RX[1] - 20),       # 西面遠處；VHXA→KXXA 嘅大圓喺接收機北面一千幾公里
    'KXXA': (RX[0] + 10, RX[1] + 40),       # 東面遠處
    'ZXXA': (RX[0] + 45, RX[1] - 20),       # ZXXA→KXXB 嘅大圓離接收機五千幾公里
    'KXXB': (RX[0] + 45, RX[1] + 40),
    'VIXA': (RX[0] + 10, RX[1] + 45),       # 「其他」區域，方向同 KXXA 差唔多
    'RJXA': (RX[0] + 2, RX[1]),             # 附近：RJXA→RJXB 喺接收機頭頂過
    'RJXB': (RX[0] - 2, RX[1]),
    'RKXA': (RX[0], RX[1] + 3),
}
VRS_AIRPORTS = {code: {'lat': lat, 'lon': lon} for code, (lat, lon) in AIRPORTS.items()}
EASTBOUND = ((-100, 20), (100, 50))         # 高空向東：格仔 (3, 1, level, high)
SOUTHBOUND = ((40, 100), (10, -100))        # 低空向南落緊：格仔 (8, 3, descent, low)
E_CELL, S_CELL = (3, 1, 'level', 'high'), (8, 3, 'descent', 'low')


def at(day, hour=0, minute=0):
    return health.day_start(day) + hour * HOUR + minute * MIN


def spot(x, y):
    """相對接收機嘅（東, 北）km → (lat, lon)。"""
    return RX[0] + y / 110.574, RX[1] + x / EAST


def fly(start, path, alt=(35000, 35000), n=11, minutes=10, track=None):
    """由 path[0] 直飛去 path[1]（相對接收機嘅 km），回 `[(ts, lat, lon, alt, track)]`。"""
    (x0, y0), (x1, y1) = path
    points = []
    for i in range(n):
        f = i / (n - 1)
        lat, lon = spot(x0 + (x1 - x0) * f, y0 + (y1 - y0) * f)
        points.append((start + f * minutes * MIN, lat, lon, alt[0] + (alt[1] - alt[0]) * f, track))
    return points


def descend(start):
    return fly(start, SOUTHBOUND, alt=(9000, 3000))


def one_per_fold():
    """每一份（留出驗證嘅 fold）一間航空公司嘅三字母碼。"""
    found = {}
    for a in 'ABCDEFGHIJKLMNOPQRSTUVWXYZ':
        code = f'T{a}Q'
        found.setdefault(zlib.crc32(code.encode()) % dest.FOLDS, code)
    return [found[k] for k in range(dest.FOLDS)]


AIRLINES = one_per_fold()


class RegionTests(unittest.TestCase):

    def test_ICAO前綴分區(self):
        cases = {'RJTT': 'tokyo', 'RJAA': 'tokyo', 'RJBB': 'jp_other', 'ROAH': 'jp_other', 'RKSI': 'korea',
                 'RCTP': 'tw_hk_mo', 'VHHH': 'tw_hk_mo', 'VMMC': 'tw_hk_mo', 'ZBAA': 'cn', 'ZKPY': 'other',
                 'ZMUB': 'other', 'ZSPD': 'cn', 'RPLL': 'sea', 'VTBS': 'sea', 'VVTS': 'sea', 'VLVT': 'sea',
                 'VDPP': 'sea', 'VYYY': 'sea', 'WSSS': 'sea', 'KLAX': 'na', 'CYVR': 'na', 'PANC': 'na',
                 'MMMX': 'na', 'PHNL': 'oceania', 'PGUM': 'oceania', 'PKMJ': 'oceania', 'PTPN': 'oceania',
                 'PWAK': 'oceania', 'YSSY': 'oceania', 'NZAA': 'oceania', 'EGLL': 'eu_ru_me',
                 'LFPG': 'eu_ru_me', 'UUEE': 'eu_ru_me', 'OMDB': 'eu_ru_me', 'VIDP': 'other', 'SBGR': 'other',
                 'MGGT': 'other', 'PLCH': 'other'}
        for code, expected in cases.items():
            with self.subTest(code=code):
                self.assertEqual(dest.region(code), expected)
        self.assertLessEqual(set(cases.values()), set(dest.REGIONS))
        for bad in (None, '', 'HND', 'RJTTX', 1234):
            self.assertIsNone(dest.region(bad))

    def test_航班式呼號(self):
        for callsign in ('CPA450', 'ana12 ', ' cpa450', 'UPS9X'):
            self.assertTrue(dest.is_flight(callsign), callsign)
        for callsign in ('JA123A', 'N123AB', '7C1101', 'JAL', '@@@@@@@@', '', None, 123):
            self.assertFalse(dest.is_flight(callsign), callsign)


class TrackTests(unittest.TestCase):

    def test_清理_按時間排_去重_剔走範圍外(self):
        far = (at(BASE, 0, 3), *spot(0, dest.RADIUS_KM + 5), 30000, 90)
        points = [(at(BASE, 0, 2), *spot(20, 0), 30000, None), (at(BASE, 0, 0), *spot(0, 0), None, 90),
                  (at(BASE, 0, 1), *spot(0, 0), 30000, 90), far]
        track = dest.clean(points, RX)
        self.assertEqual([p[0] for p in track], [at(BASE, 0, 0), at(BASE, 0, 2)])   # 重複位置同範圍外嘅唔要
        self.assertAlmostEqual(track[1][1], 20, places=6)
        self.assertAlmostEqual(track[1][2], 0, places=6)
        self.assertEqual(track[1][5:], spot(20, 0))
        self.assertEqual(dest.clean([], RX), [])
        edge = [(1, *spot(0, dest.RADIUS_KM - 1), 30000, 0)]
        self.assertEqual(len(dest.clean(edge, RX)), 1)

    def test_跨180度經線(self):
        track = dest.clean([(1, 0.0, -179.9, 30000, 0)], (0.0, 179.9))
        self.assertAlmostEqual(track[0][1], 0.2 * 111.320, places=3)

    def test_航向_首尾連線(self):
        self.assertAlmostEqual(dest.heading(dest.clean(fly(0, ((-50, 0), (50, 0))), RX)), 90, places=3)
        self.assertAlmostEqual(dest.heading(dest.clean(fly(0, ((0, -50), (0, 50))), RX)), 0, places=3)
        self.assertAlmostEqual(dest.heading(dest.clean(fly(0, ((50, 0), (-50, 0))), RX)), 270, places=3)
        # 啱啱夠遠（MIN_MOVE_KM）就用首尾連線，唔理飛機回報乜
        moved = dest.clean(fly(0, ((0, 0), (dest.MIN_MOVE_KM + 0.01, 0)), n=2, track=200), RX)
        self.assertAlmostEqual(dest.heading(moved), 90, places=3)

    def test_航向_太短用回報航向_兜圈就冇(self):
        short = ((0, 0), (dest.MIN_MOVE_KM - 0.5, 0))
        self.assertAlmostEqual(dest.heading(dest.clean(fly(0, short, n=2, track=200), RX)), 200, places=3)
        one = dest.clean([(0, *spot(0, 0), 30000, 350), (60, *spot(1, 0), 30000, 10)], RX)
        self.assertAlmostEqual(dest.heading(one) % 360, 0, places=3)        # 圓均值：350 同 10 中間係 0
        circling = dest.clean([(0, *spot(0, 0), 30000, 0), (60, *spot(1, 0), 30000, 180)], RX)
        self.assertIsNone(dest.heading(circling))
        self.assertIsNone(dest.heading(dest.clean(fly(0, short, n=2), RX)))     # 冇回報航向
        self.assertIsNone(dest.heading([]))
        # 三個入面兩個同向、一個反向：合力啱啱三分一，未夠一半，當兜圈
        mixed = dest.clean([(0, *spot(0, 0), 1, 90), (60, *spot(1, 0), 1, 90), (120, *spot(2, 0), 1, 270)], RX)
        self.assertIsNone(dest.heading(mixed))

    def test_格仔(self):
        self.assertEqual(dest.cell(dest.clean(fly(0, EASTBOUND), RX)), E_CELL)
        self.assertEqual(dest.cell(dest.clean(descend(0), RX)), S_CELL)
        climb = dest.cell(dest.clean(fly(0, EASTBOUND, alt=(12000, 20000)), RX))
        self.assertEqual(climb, (3, 1, 'climb', 'mid'))
        # 界線：頭尾各取 3 點中位數；10 分鐘升降咗幾多，除返就係升降率，要過 CLIMB_FPM 先算升／降
        def trend(change):
            points = [(i * MIN, *spot(-100 + 20 * i, 30), alt, None)
                      for i, alt in enumerate([30000] * 3 + [28000] * 5 + [30000 + change] * 3)]
            return dest.cell(dest.clean(points, RX))[2]
        edge = dest.CLIMB_FPM * 10
        self.assertEqual([trend(edge), trend(edge + 10), trend(-edge), trend(-edge - 10)],
                         ['level', 'climb', 'level', 'descent'])
        for end, level in ((dest.LOW_FT - 1, 'low'), (dest.LOW_FT, 'mid'), (dest.MID_FT - 1, 'mid'),
                           (dest.MID_FT, 'high')):
            with self.subTest(end=end):
                self.assertEqual(dest.cell(dest.clean(fly(0, EASTBOUND, alt=(end, end)), RX))[3], level)

    def test_格仔_航跡唔夠好就冇(self):
        self.assertIsNone(dest.cell(dest.clean(fly(0, EASTBOUND, n=dest.MIN_POS - 1), RX)))
        self.assertIsNotNone(dest.cell(dest.clean(fly(0, EASTBOUND, n=dest.MIN_POS), RX)))
        short = ((0, 0), (dest.MIN_PATH_KM - 1, 0))
        self.assertIsNone(dest.cell(dest.clean(fly(0, short), RX)))
        self.assertIsNotNone(dest.cell(dest.clean(fly(0, ((0, 0), (dest.MIN_PATH_KM + 1, 0))), RX)))
        # 200 km 用 7 分鐘飛完 = 1,714 km/h：跳點
        self.assertIsNone(dest.cell(dest.clean(fly(0, EASTBOUND, minutes=7), RX)))
        self.assertIsNotNone(dest.cell(dest.clean(fly(0, EASTBOUND, minutes=9), RX)))
        no_alt = [(ts, lat, lon, None, track) for ts, lat, lon, _alt, track in fly(0, EASTBOUND)]
        self.assertIsNone(dest.cell(dest.clean(no_alt, RX)))
        # 頭或者尾嗰三個位置全部冇高度：一樣判斷唔到
        for blank in (range(3), range(8, 11)):
            points = [(ts, lat, lon, None if i in blank else alt, track)
                      for i, (ts, lat, lon, alt, track) in enumerate(fly(0, EASTBOUND))]
            self.assertIsNone(dest.cell(dest.clean(points, RX)), blank)

    def test_格仔_高度用頭尾三點中位數_級數睇尾(self):
        points = fly(0, EASTBOUND)
        # 第一點冇高度、最後一點係跳咗嘅讀數：唔影響
        points[0] = (*points[0][:3], None, None)
        points[-1] = (*points[-1][:3], 0, None)
        self.assertEqual(dest.cell(dest.clean(points, RX)), E_CELL)
        # 由低空升上中層：高度級睇尾段（而家喺邊），唔係睇起點
        self.assertEqual(dest.cell(dest.clean(fly(0, EASTBOUND, alt=(8000, 20000)), RX)), (3, 1, 'climb', 'mid'))


class RouteTests(unittest.TestCase):

    def test_方位(self):
        self.assertAlmostEqual(dest.bearing((0, 0), (10, 0)), 0, places=6)
        self.assertAlmostEqual(dest.bearing((0, 0), (0, 10)), 90, places=6)
        self.assertAlmostEqual(dest.bearing((0, 0), (-10, 0)), 180, places=6)
        self.assertAlmostEqual(dest.bearing((0, 0), (0, -10)), 270, places=6)
        self.assertEqual(dest.apart(350, 10), 20)
        self.assertEqual(dest.apart(10, 350), 20)
        self.assertEqual(dest.apart(90, 270), 180)

    def test_測試用航線嘅距離(self):
        far = vrs_routes.nearest_leg(['VHXA', 'KXXA'], VRS_AIRPORTS, RX)
        self.assertTrue(vrs_routes.MAX_KM < far[2] <= dest.FAR_MAX_KM, far[2])
        self.assertGreater(vrs_routes.nearest_leg(['ZXXA', 'KXXB'], VRS_AIRPORTS, RX)[2], dest.FAR_MAX_KM)
        self.assertLess(vrs_routes.nearest_leg(['RJXA', 'RJXB'], VRS_AIRPORTS, RX)[2], vrs_routes.MAX_KM)

    def test_方向夾唔夾(self):
        origin, target = AIRPORTS['VHXA'], AIRPORTS['KXXA']
        east = dest.clean(fly(0, EASTBOUND), RX)
        west = dest.clean(fly(0, EASTBOUND[::-1]), RX)
        north = dest.clean(fly(0, ((0, -100), (0, 100))), RX)
        self.assertIs(dest.on_route(east, origin, target), True)
        self.assertIs(dest.on_route(west, origin, target), False)
        self.assertIs(dest.on_route(north, origin, target), False)
        self.assertIs(dest.on_route(east, AIRPORTS['VIXA'], target), False)     # 向住目的地，但出發地都喺前面
        self.assertIs(dest.on_route(east, origin, spot(0, 3000)), False)        # 背住出發地，但目的地喺側邊（正北）
        # 目的地嗰邊嘅界線：出發地喺正後面，目的地偏開啱啱 ANGLE 度
        level = dest.clean(fly(0, ((-100, 0), (100, 0))), RX)
        behind = spot(-2000, 0)
        offset = dest.apart(dest.heading(level), dest.bearing(level[len(level) // 2][5:7], spot(1000, 1000)))
        self.assertTrue(40 < offset < 50, offset)
        with mock.patch.object(dest, 'ANGLE', offset):
            self.assertIs(dest.on_route(level, behind, spot(1000, 1000)), True)
        with mock.patch.object(dest, 'ANGLE', offset - 0.001):
            self.assertIs(dest.on_route(level, behind, spot(1000, 1000)), False)
        self.assertIsNone(dest.on_route([], origin, target))
        # 得一個位置都得：用飛機回報嘅航向
        single = dest.clean([(0, *spot(0, 30), 35000, 80)], RX)
        self.assertIs(dest.on_route(single, origin, target), True)
        # 界線：相差啱啱 ANGLE 度仲算夾
        here = east[len(east) // 2][5:7]
        course = dest.heading(east)
        need = max(dest.apart(course, dest.bearing(here, target)),
                   dest.apart((course + 180) % 360, dest.bearing(here, origin)))
        self.assertLess(need, dest.ANGLE)
        with mock.patch.object(dest, 'ANGLE', need):
            self.assertIs(dest.on_route(east, origin, target), True)
        with mock.patch.object(dest, 'ANGLE', need - 0.001):
            self.assertIs(dest.on_route(east, origin, target), False)

    def test_方位由飛機位置計_唔係由接收機(self):
        # 飛機喺接收機南面三百公里向東北飛：由飛機睇目的地喺東北（夾），由接收機睇就偏咗去東
        origin, target = spot(-600, -900), spot(300, 0)
        track = dest.clean(fly(0, ((-100, -400), (0, -300)), minutes=10), RX)
        self.assertAlmostEqual(dest.heading(track), 45, places=3)
        self.assertGreater(dest.apart(45, dest.bearing(RX, target)), 40)
        self.assertLess(dest.apart(45, dest.bearing(track[len(track) // 2][5:7], target)), 10)
        self.assertIs(dest.on_route(track, origin, target), True)

    def test_航線嘅目的地區域(self):
        self.assertEqual(dest.route_region(['RJXA', 'RKXA'], VRS_AIRPORTS, RX), 'korea')
        # 多段：揀最近接收機嗰段（RJXA→RJXB），唔係最後一個機場
        self.assertEqual(dest.route_region(['RJXA', 'RJXB', 'KXXA'], VRS_AIRPORTS, RX), 'jp_other')
        # 機場冇座標：用最後一個機場
        self.assertEqual(dest.route_region(['RJXA', 'RCQQ'], VRS_AIRPORTS, RX), 'tw_hk_mo')


class TableTests(unittest.TestCase):

    def test_格仔要夠樣本同夠一致(self):
        enough = [('a', 'na')] * dest.MIN_CELL_N
        self.assertEqual(dest.build_table(enough), {'a': 'na'})
        self.assertEqual(dest.build_table(enough[1:]), {})
        self.assertEqual(dest.build_table([('a', 'na')] * 95 + [('a', 'cn')] * 5), {'a': 'na'})
        self.assertEqual(dest.build_table(enough[1:] + [('a', 'cn')]), {'a': 'na'})    # 樣本數計成格，唔係淨計最多嗰個區域
        self.assertEqual(dest.build_table([('a', 'na')] * 94 + [('a', 'cn')] * 6), {})
        both = dest.build_table(enough + [('b', 'cn')] * 40 + [('c', 'sea')] * 3)
        self.assertEqual(both, {'a': 'na', 'b': 'cn'})

    def test_留出驗證量度未見過嘅航空公司(self):
        samples = [('a', 'na', code) for code in AIRLINES for _ in range(20)]
        self.assertEqual(dest.holdout(samples), {'na': [100, 100]})
        # 得一間公司：留出嗰陣冇其他公司可以砌表，一次都估唔到
        self.assertEqual(dest.holdout([('a', 'na', AIRLINES[0])] * 200), {})
        # 多一間公司嘅班次去第二度：留出佢嗰陣其餘公司話「na」，全錯
        odd = next(code for code in (f'ZZ{a}' for a in 'ABCDEFGHIJKLMNOPQRSTUVWXYZ')
                   if zlib.crc32(code.encode()) % dest.FOLDS == zlib.crc32(AIRLINES[0].encode()) % dest.FOLDS)
        mixed = samples + [('a', 'cn', odd)] * 4
        scores = dest.holdout(mixed)
        # 留出 AIRLINES[0] 嗰份（連 odd）：表係其餘 80 個「na」→ 估 24 次中 20 次；
        # 留出其他份：表有 80 個 na + 4 個 cn（95.2%）→ 每份估 20 次全中
        self.assertEqual(scores, {'na': [104, 100]})

    def test_過關區域(self):
        n = dest.MIN_CHECK_N
        self.assertEqual(dest.trusted({'na': [n, n], 'cn': [n - 1, n - 1], 'other': [500, 500]}), {'na'})
        self.assertEqual(dest.trusted({'na': [n, 27], 'cn': [n, 26]}), {'na'})      # 30 次中 27 次 = 九成
        self.assertEqual(dest.trusted({}), set())


class World:
    """砌一批 pass：`rows` 畀 `dest.analyse()`，其餘係佢要嘅航線表。"""

    def __init__(self):
        self.rows, self.near, self.vrs, self.n = [], {}, {}, 0

    def add(self, flight, points, routed=False):
        self.n += 1
        key = f'{self.n:06x}|{self.n}'
        self.rows.append((key, flight, routed, points))
        return key

    def analyse(self):
        return dest.analyse(self.rows, self.near, self.vrs, VRS_AIRPORTS, RX)

    def far(self, count, path=EASTBOUND, codes=('VHXA', 'KXXA'), prefix='FAR'):
        """`count` 個 VRS 有遠航線嘅班次。"""
        keys = []
        for i in range(count):
            callsign = f'{prefix}{i + 1}'
            self.vrs[callsign] = list(codes)
            keys.append(self.add(callsign, fly(i * HOUR, path)))
        return keys

    def known(self, per_airline=20, codes=('RJXA', 'RJXB'), points=descend, number=1):
        """每間公司 `per_airline` 個有航線嘅班次（預設向南落緊，去 RJXB）。"""
        for code in AIRLINES:
            self.near[f'{code}{number}'] = list(codes)
            for i in range(per_airline):
                self.add(f'{code}{number}', points(i * HOUR), routed=True)


class AnalyseTests(unittest.TestCase):

    def test_VRS遠航線方向夾就用(self):
        world = World()
        keys = world.far(40)
        estimates, summary = world.analyse()
        self.assertEqual(estimates, {key: ('na', 'route', f'FAR{i + 1}') for i, key in enumerate(keys)})
        self.assertEqual(summary['targets'], 40)
        self.assertEqual(summary['estimated'], 40)
        self.assertEqual(summary['by_source'], {'route': 40, 'track': 0})
        self.assertEqual(summary['by_region'], {'na': {'route': 40, 'track': 0}})
        self.assertEqual(summary['route_check'], {'n': 40, 'agreed': 40, 'ok': True})

    def test_方向唔夾_太遠_冇航向都唔用遠航線(self):
        world = World()
        world.far(36)
        west = world.far(2, path=EASTBOUND[::-1], prefix='WST')
        too_far = world.far(1, codes=('ZXXA', 'KXXB'), prefix='TOO')
        world.vrs['NOP1'] = ['VHXA', 'KXXA']
        blind = world.add('NOP1', [])                   # 冇位置：判斷唔到方向
        estimates, summary = world.analyse()
        for key in (*west, *too_far, blind):
            self.assertNotIn(key, estimates)
        self.assertEqual(summary['targets'], 40)
        self.assertEqual(summary['estimated'], 36)
        # 太遠同冇航向嗰啲唔入自我檢查；方向唔夾嗰兩個入，但唔計做夾
        self.assertEqual(summary['route_check'], {'n': 38, 'agreed': 36, 'ok': True})

    def test_遠航線嘅距離界線(self):
        world = World()
        world.far(dest.MIN_CHECK_N)
        distance = vrs_routes.nearest_leg(['VHXA', 'KXXA'], VRS_AIRPORTS, RX)[2]
        with mock.patch.object(dest, 'FAR_MAX_KM', distance):
            self.assertEqual(world.analyse()[1]['route_check']['n'], dest.MIN_CHECK_N)
        with mock.patch.object(dest, 'FAR_MAX_KM', distance - 0.01):
            estimates, summary = world.analyse()
        self.assertEqual((estimates, summary['route_check']['n']), ({}, 0))

    def test_自我檢查唔過關成個來源停用(self):
        world = World()
        world.far(24)
        world.far(6, path=EASTBOUND[::-1], prefix='WST')
        estimates, summary = world.analyse()
        self.assertEqual(summary['route_check'], {'n': 30, 'agreed': 24, 'ok': True})      # 啱啱八成：過
        self.assertEqual(len(estimates), 24)
        world.far(1, path=EASTBOUND[::-1], prefix='WSU')
        estimates, summary = world.analyse()
        self.assertEqual(summary['route_check'], {'n': 31, 'agreed': 24, 'ok': False})
        self.assertEqual((estimates, summary['estimated']), ({}, 0))
        few = World()
        few.far(dest.MIN_CHECK_N - 1)
        estimates, summary = few.analyse()
        self.assertFalse(summary['route_check']['ok'])                     # 未夠數，驗唔到，唔用
        self.assertEqual(estimates, {})

    def test_目的地喺其他區域就唔估(self):
        world = World()
        world.far(30)
        world.known(points=lambda start: fly(start, EASTBOUND))     # 查表話向東高空 → jp_other
        elsewhere = world.far(1, codes=('VHXA', 'VIXA'), prefix='OTH')
        estimates, summary = world.analyse()
        self.assertNotIn(elsewhere[0], estimates)       # VRS 話去「其他」而方向又夾：唔好再攞去查表亂估
        self.assertEqual(summary['route_check']['agreed'], 31)

    def test_有航線嘅班次做樣本_VRS冇嘅靠查表(self):
        world = World()
        world.known()
        same = world.add('UNK7', descend(0))
        other_shape = world.add('UNK8', fly(0, EASTBOUND))
        no_track = world.add('UNK9', fly(0, EASTBOUND, n=3))
        estimates, summary = world.analyse()
        self.assertEqual(estimates, {same: ('jp_other', 'track', 'UNK7')})
        self.assertNotIn(other_shape, estimates)
        self.assertNotIn(no_track, estimates)
        self.assertEqual(summary['targets'], 3)
        self.assertEqual(summary['by_source'], {'route': 0, 'track': 1})
        self.assertEqual(summary['track_check'], {
            'samples': 100, 'cells': 1, 'regions': {'jp_other': {'n': 100, 'hits': 100, 'ok': True}}})
        self.assertEqual(summary['route_check'], {'n': 0, 'agreed': 0, 'ok': False})

    def test_遠航線過關先做樣本_唔過關就交畀查表(self):
        world = World()
        for code in AIRLINES:
            world.far(8, prefix=code)       # 5 間公司 × 8 班：遠航線過關，亦都夠砌向東高空嗰格
        unknown = world.add('UNK7', fly(0, EASTBOUND))
        estimates, summary = world.analyse()
        self.assertEqual(estimates[unknown], ('na', 'track', 'UNK7'))
        self.assertEqual(summary['track_check']['samples'], 40)
        self.assertEqual(summary['track_check']['regions'], {'na': {'n': 40, 'hits': 40, 'ok': True}})
        # 自我檢查唔過關：遠航線唔做樣本，嗰啲班次改為靠查表（呢度冇表，所以乜都估唔到）
        with mock.patch.object(dest, 'MIN_CHECK_N', 41):
            estimates, summary = world.analyse()
        self.assertEqual((estimates, summary['track_check']['samples']), ({}, 0))
        # 加返有航線嘅班次（每間公司嘅 1 號班由呢刻起有近航線，變咗樣本）：其餘 35 個遠航線班次同 UNK7 由查表估
        world.known(points=lambda start: fly(start, EASTBOUND))
        with mock.patch.object(dest, 'MIN_CHECK_N', 41), mock.patch.object(dest, 'trusted', return_value={'jp_other'}):
            estimates, summary = world.analyse()
        self.assertEqual(set(estimates.values()) - {('jp_other', 'track', 'UNK7')},
                         {('jp_other', 'track', f'{code}{i}') for code in AIRLINES for i in range(2, 9)})
        self.assertEqual((len(estimates), summary['targets']), (36, 36))
        self.assertEqual(summary['route_check'], {'n': 35, 'agreed': 35, 'ok': False})

    def test_留出驗證唔過關嘅區域唔估(self):
        world = World()
        world.known()
        key = world.add('UNK7', descend(0))
        with mock.patch.object(dest, 'holdout', return_value={'jp_other': [100, 89]}):
            estimates, summary = world.analyse()
        self.assertNotIn(key, estimates)
        self.assertEqual(summary['track_check']['regions'], {'jp_other': {'n': 100, 'hits': 89, 'ok': False}})
        self.assertEqual(summary['track_check']['cells'], 0)

    def test_唔係班次_同舊航線嘅pass唔理(self):
        world = World()
        world.known()
        ignored = [world.add('JA123A', descend(0)), world.add(None, descend(0)), world.add('', descend(0)),
                   world.add('OLD12', descend(0), routed=True)]         # 航線由舊 FR24 快照嚟
        estimates, summary = world.analyse()
        self.assertEqual(summary['targets'], 0)
        self.assertEqual(summary['track_check']['samples'], 100)        # 亦都唔做樣本
        for key in ignored:
            self.assertNotIn(key, estimates)

    def test_有航線但DB未寫入嘅pass_做樣本唔做目標(self):
        world = World()
        world.known()
        world.add(f'{AIRLINES[0]}1', descend(0))        # callsign_routes 有，但 pass 嗰行未有目的地
        estimates, summary = world.analyse()
        self.assertEqual((estimates, summary['targets'], summary['track_check']['samples']), ({}, 0, 101))

    def test_樣本嘅區域_多段航線揀最近嗰段_冇座標用最後一個機場(self):
        world = World()
        world.known(codes=('RJXA', 'RJXB', 'KXXA'))                 # 最近接收機嗰段係 RJXA→RJXB
        _estimates, summary = world.analyse()
        self.assertEqual(list(summary['track_check']['regions']), ['jp_other'])
        world = World()
        world.known(codes=('RCQQ', 'RCQR'))                         # 兩個機場都冇座標：計唔到邊段最近
        _estimates, summary = world.analyse()
        self.assertEqual(list(summary['track_check']['regions']), ['tw_hk_mo'])

    def test_區域次序固定_數字全部係整數(self):
        world = World()
        world.far(32)
        world.known(codes=('RJXA', 'RKXA'), points=lambda start: fly(start, ((0, 100), (0, -100))), number=2)
        world.known()
        world.add('UNK7', descend(0))
        _estimates, summary = world.analyse()
        self.assertEqual(list(summary['by_region']), ['jp_other', 'na'])        # 跟 REGIONS 嘅次序
        self.assertEqual(list(summary['track_check']['regions']), ['jp_other', 'korea'])

        def walk(value):
            if isinstance(value, dict):
                for key, item in value.items():
                    self.assertIsInstance(key, str)
                    walk(item)
            else:
                self.assertIn(type(value), (int, bool), value)     # 冇浮點數：位置、距離、方位唔會混入去
        walk(summary)


class LateTests(unittest.TestCase):

    def test_事後對返(self):
        near = {'AAA1': ['RJXA', 'RKXA'], 'BBB2': ['RJXA', 'RKXA'], 'CCC3': ['RJXA', 'RJXB']}
        log = [{'date': '2026-12-01', 'callsign': 'AAA1', 'region': 'na'},
               {'date': '2026-12-02', 'callsign': 'AAA1', 'region': 'korea'},      # 同一個呼號：淨係計最近嗰次
               {'date': '2026-12-02', 'callsign': 'BBB2', 'region': 'cn'},
               {'date': '2026-11-30', 'callsign': 'CCC3', 'region': 'jp_other'},    # 太舊
               {'date': '2026-12-02', 'callsign': 'DDD4', 'region': 'na'},          # 仲未有航線
               {'date': '2026-12-02', 'region': 'na'}, {}]
        score = dest.late_score(log, near, VRS_AIRPORTS, RX, '2026-12-01')
        self.assertEqual(score, {'n': 2, 'hits': 1})
        self.assertEqual(dest.late_score(log, near, VRS_AIRPORTS, RX, '2026-11-30'), {'n': 3, 'hits': 2})
        self.assertEqual(dest.late_score([], near, VRS_AIRPORTS, RX, '2026-12-01'), {'n': 0, 'hits': 0})


class ReceiverTests(unittest.TestCase):

    def test_接收機位置由設定檔讀_冇就None(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(mock.patch.object(runtime, 'ROOT', root))
        self.assertIsNone(runtime.receiver())                               # 冇設定檔
        (root / 'src').mkdir()
        config = root / 'src' / 'config.json'
        for text in ('{}', '{"receiver": {"lat": 1.5}}', '{"receiver": {"lat": "x", "lon": 2}}', 'not json',
                     '{"receiver": null}'):
            config.write_text(text, encoding='utf-8')
            self.assertIsNone(runtime.receiver(), text)
        config.write_text('{"receiver": {"name": "r", "lat": 1.5, "lon": "2.25"}}', encoding='utf-8')
        self.assertEqual(runtime.receiver(), (1.5, 2.25))


def stamp(ts):
    return datetime.fromtimestamp(ts, timezone.utc).isoformat(timespec='microseconds')


class DestConn:
    """dest 工作用到嘅三個查詢：`aircraft_passes`、`sightings_raw`（有位置嘅）、`callsign_routes`。"""

    def __init__(self):
        self.passes, self.raw, self.near, self.n = [], [], {}, 0
        self.closed = False

    def add(self, flight, points, routed=False, start=None, icao=None):
        """加一個 pass 同佢嘅位置；回 dest.json 用嘅 key。冇畀 icao 就每個 pass 一架新機。"""
        self.n += 1
        icao = icao or f'{self.n:06x}'
        first = points[0][0] if points else start
        last = points[-1][0] if points else start + MIN
        self.passes.append((icao, stamp(first), stamp(last), health.day_name(health.jday(first)), flight, routed))
        self.raw += [(stamp(ts), icao, lat, lon, alt, track) for ts, lat, lon, alt, track in points]
        return f'{icao}|{stamp(first)}'

    def cursor(self):
        return self

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def execute(self, sql, params=None):
        if 'sightings_raw' in sql:
            assert 'lat IS NOT NULL' in sql and 'lon IS NOT NULL' in sql, sql
            self.result = [row for row in self.raw if params[0] <= row[0] < params[1]]
        elif 'callsign_routes' in sql:
            self.result = [(callsign, '-'.join(codes)) for callsign, codes in self.near.items()]
        elif 'aircraft_passes' in sql:
            self.result = [row for row in self.passes if row[3] >= params[0]]
        else:
            raise AssertionError(sql)

    def fetchall(self):
        return self.result

    def close(self):
        self.closed = True


def write_vrs(root, routes):
    """假嘅 VRS standing-data：AIRPORTS 入面嘅機場，加 `{呼號: 機場碼 list}`。"""
    folder = Path(root, 'airports', 'schema-01', 'X')
    folder.mkdir(parents=True)
    lines = ['﻿Code,Name,ICAO,IATA,Location,CountryISO2,Latitude,Longitude,AltitudeFeet']
    lines += [f'{code},{code} Field,{code},,,XX,{lat},{lon},10' for code, (lat, lon) in AIRPORTS.items()]
    (folder / 'X.csv').write_text('\n'.join(lines) + '\n', encoding='utf-8')
    folder = Path(root, 'routes', 'schema-01', 'F')
    folder.mkdir(parents=True)
    lines = ['﻿Callsign,Code,Number,AirlineCode,AirportCodes']
    lines += [f'{callsign},{callsign[:3]},{callsign[3:]},{callsign[:3]},{"-".join(codes)}'
              for callsign, codes in routes.items()]
    (folder / 'FAR.csv').write_text('\n'.join(lines) + '\n', encoding='utf-8')


class DestTickTests(unittest.TestCase):
    """成個工作：讀假 DB 同假 VRS 資料，寫 dest.json 同 dest-log.jsonl。"""

    TODAY = BASE + 40

    def setUp(self):
        self.dir = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.vrs = Path(self.enterContext(tempfile.TemporaryDirectory()))
        routes = {f'FAR{i}': ['VHXA', 'KXXA'] for i in range(1, 5)}
        routes['TOO9'] = ['ZXXA', 'KXXB']
        write_vrs(self.vrs, routes)
        self.conn = conn = DestConn()
        self.enterContext(mock.patch.object(runtime, 'connect_ro', return_value=conn))
        self.enterContext(mock.patch.object(runtime, 'receiver', return_value=RX))
        self.enterContext(mock.patch.object(runtime, 'VRS_DIR', self.vrs))
        today = self.TODAY
        self.far = {}       # 日 → 嗰日四個遠航線班次嘅 key
        for day in range(today - 8, today):
            self.far[day] = [conn.add(f'FAR{i}', fly(at(day, 3 + i), EASTBOUND)) for i in range(1, 5)]
        for code in AIRLINES:
            conn.near[f'{code}1'] = ['RJXA', 'RJXB']
            for i in range(20):
                conn.add(f'{code}1', descend(at(today - 5 + i % 5, 10 + i // 5)), routed=True)
        self.unknown = conn.add('UNK7', descend(at(today - 1, 20)))
        self.too_far = conn.add('TOO9', fly(at(today - 1, 21), EASTBOUND))
        self.this_morning = conn.add('FAR1', fly(at(today, 6), EASTBOUND))
        self.tonight = conn.add('FAR2', fly(at(today, 22), EASTBOUND))     # 「而家」之後：未發生
        conn.add('JA123A', descend(at(today - 1, 9)))
        conn.add('OLD12', descend(at(today - 1, 9)), routed=True)

    def _tick(self, now):
        with redirect_stdout(io.StringIO()) as out:
            failed = tasks.run_tick(now=now, ml_dir=self.dir, only={'dest'})
        self.out = out.getvalue()
        return failed, [json.loads(line) for line in self.out.splitlines()]

    def _doc(self):
        return json.loads((self.dir / 'dest.json').read_text(encoding='utf-8'))

    def test_第一次行_寫輸出同補紀錄(self):
        now = at(self.TODAY, 12)
        failed, events = self._tick(now)
        self.assertEqual(failed, 0)
        self.assertEqual([e['event'] for e in events], ['dest_built', 'tick'])
        self.assertEqual(events[-1]['dest'], {'estimated': 34})
        doc = self._doc()
        self.assertEqual((doc['schema'], doc['generated_at'], doc['model_version'], doc['method']),
                         (SCHEMA, runtime.iso(now), dest.MODEL_VERSION, dest.METHOD))
        self.assertEqual((doc['fallback'], doc['fallback_reason']), (False, None))
        self.assertEqual((doc['day'], doc['logged_through'], doc['window_days']),
                         (health.day_name(self.TODAY), health.day_name(self.TODAY - 1), dest.WINDOW_DAYS))
        # 目標：32 個舊嘅遠航線班次 + 今朝嗰個 + UNK7 + TOO9；今晚嗰個未發生，登記號碼同舊航線唔計
        self.assertEqual((doc['targets'], doc['estimated']), (35, 34))
        self.assertEqual(doc['by_source'], {'route': 33, 'track': 1})
        self.assertEqual(doc['by_region'], {'jp_other': {'route': 0, 'track': 1}, 'na': {'route': 33, 'track': 0}})
        self.assertEqual(doc['route_check'], {'n': 33, 'agreed': 33, 'ok': True})
        self.assertEqual(doc['track_check']['regions']['jp_other'], {'n': 100, 'hits': 100, 'ok': True})
        self.assertEqual(doc['late'], {'n': 0, 'hits': 0, 'days': dest.LATE_DAYS})
        estimates = doc['estimates']
        self.assertEqual(len(estimates), 34)
        self.assertEqual(estimates[self.unknown], ['jp_other', 'track'])
        self.assertEqual(estimates[self.this_morning], ['na', 'route'])
        self.assertEqual(estimates[self.far[self.TODAY - 8][0]], ['na', 'route'])
        self.assertNotIn(self.too_far, estimates)
        self.assertNotIn(self.tonight, estimates)
        self.assertEqual(list(estimates), sorted(estimates))
        # 紀錄：到尋日為止；今日嗰個聽日先記。尋日之前嘅係補記
        log = runtime.read_jsonl(self.dir / 'dest-log.jsonl')
        self.assertEqual(len(log), 33)
        self.assertEqual({r['date'] for r in log},
                         {health.day_name(day) for day in range(self.TODAY - 8, self.TODAY)})
        yesterday = [r for r in log if r['date'] == health.day_name(self.TODAY - 1)]
        self.assertEqual(len(yesterday), 5)
        self.assertTrue(all('seeded' not in r for r in yesterday))
        self.assertTrue(all(r['seeded'] for r in log if r['date'] < health.day_name(self.TODAY - 1)))
        record = next(r for r in log if r['key'] == self.unknown)
        self.assertEqual(record, {'date': health.day_name(self.TODAY - 1), 'key': self.unknown,
                                  'callsign': 'UNK7', 'region': 'jp_other', 'source': 'track'})
        self.assertEqual(events[0]['logged'], 33)
        self.assertTrue(self.conn.closed)

    def test_一個鐘重建一次_跨日先記紀錄(self):
        now = at(self.TODAY, 12, 3)
        self._tick(now)
        before = (self.dir / 'dest.json').read_bytes()
        failed, events = self._tick(now + 5 * MIN)
        self.assertEqual([e['event'] for e in events], ['tick'])                 # 同一個鐘：唔重建
        self.assertEqual(events[-1]['dest'], {'estimated': 34})
        self.assertEqual((self.dir / 'dest.json').read_bytes(), before)
        failed, events = self._tick(at(self.TODAY, 13, 1))                      # 下一個鐘：重建，但紀錄一日記一次
        self.assertEqual([e['event'] for e in events], ['dest_built', 'tick'])
        self.assertEqual(events[0]['logged'], 0)
        self.assertEqual(self._doc()['generated_at'], runtime.iso(at(self.TODAY, 13, 1)))
        self.assertEqual(len(runtime.read_jsonl(self.dir / 'dest-log.jsonl')), 33)
        # 啱啱過午夜未日結：午夜前嗰啲 pass 可能未完（下面嗰個 23:50 先飛過）
        midnight = self.conn.add('FAR4', fly(at(self.TODAY, 23, 50), EASTBOUND))
        failed, events = self._tick(at(self.TODAY + 1, 0, 2))
        self.assertEqual((failed, events[0]['logged']), (0, 0))
        self.assertNotIn(midnight, self._doc()['estimates'])
        failed, events = self._tick(at(self.TODAY + 1, 1, 2))                   # 過咗 LOG_DELAY：記尋日
        self.assertEqual((failed, events[0]['logged']), (0, 3))
        log = runtime.read_jsonl(self.dir / 'dest-log.jsonl')
        self.assertEqual([r['key'] for r in log[33:]], sorted([self.this_morning, self.tonight, midnight]))
        self.assertTrue(all('seeded' not in r for r in log[33:]))
        self.assertEqual(self._doc()['logged_through'], health.day_name(self.TODAY))
        failed, events = self._tick(at(self.TODAY + 1, 2, 2))
        self.assertEqual(events[0]['logged'], 0)
        self.assertEqual(self._doc()['late'], {'n': 0, 'hits': 0, 'days': dest.LATE_DAYS})   # 冇重計，照抄

    def test_job停咗幾日_返嚟補記(self):
        self._tick(at(self.TODAY, 12))
        extra = self.conn.add('FAR3', fly(at(self.TODAY + 1, 5), EASTBOUND))
        self._tick(at(self.TODAY + 3, 9))
        log = runtime.read_jsonl(self.dir / 'dest-log.jsonl')[33:]
        self.assertEqual({r['key'] for r in log}, {self.this_morning, self.tonight, extra})
        # 補記嘅係尋日之前嘅日子：標明
        self.assertTrue(all(r['seeded'] for r in log))
        self.assertEqual(self._doc()['logged_through'], health.day_name(self.TODAY + 2))

    def test_dest檔冇咗_唔會重複記(self):
        self._tick(at(self.TODAY, 12))
        (self.dir / 'dest.json').unlink()
        self._tick(at(self.TODAY, 12, 5))
        self.assertEqual(len(runtime.read_jsonl(self.dir / 'dest-log.jsonl')), 33)

    def test_舊格式嘅檔會重建(self):
        now = at(self.TODAY, 12)
        runtime.write_json_atomic(self.dir / 'dest.json', {'schema': SCHEMA + 1, 'built_hour': int(now // HOUR),
                                                           'day': health.day_name(self.TODAY),
                                                           'logged_through': '9999-12-31', 'estimated': 7})
        failed, events = self._tick(now)
        self.assertEqual([e['event'] for e in events], ['dest_built', 'tick'])
        self.assertEqual(events[0]['logged'], 33)       # 舊格式嘅「記到邊日」唔信

    def test_之後有咗航線就對返(self):
        self._tick(at(self.TODAY, 12))
        self.conn.near['UNK7'] = ['RJXA', 'RJXB']       # 第二日 VRS 加咗呢個呼號，目的地同估嘅一樣
        self.conn.near['FAR4'] = ['RJXA', 'RKXA']       # 呢個就同估嘅（na）唔同
        failed, events = self._tick(at(self.TODAY + 1, 1, 5))
        doc = self._doc()
        self.assertEqual(doc['late'], {'n': 2, 'hits': 1, 'days': dest.LATE_DAYS})
        self.assertEqual(events[0]['late'], doc['late'])
        self.assertNotIn(self.unknown, doc['estimates'])        # 而家有航線，唔使再估

    def test_今日嘅估計_跨日記低_之後有航線先對返(self):
        self._tick(at(self.TODAY, 12))
        fresh = self.conn.add('UNK8', descend(at(self.TODAY, 15)))      # 今日先第一次見
        self._tick(at(self.TODAY, 16))
        self.assertEqual(self._doc()['estimates'][fresh], ['jp_other', 'track'])
        self._tick(at(self.TODAY + 1, 1, 5))                            # 跨日：記低
        self.assertEqual(self._doc()['late']['n'], 0)
        self.conn.near['UNK8'] = ['RJXA', 'RJXB']                       # 之後 VRS 加咗呢個呼號
        self._tick(at(self.TODAY + 1, 5, 5))
        self.assertEqual(self._doc()['late']['n'], 0)                   # 一日對一次，下次跨日先計
        self._tick(at(self.TODAY + 2, 1, 5))
        self.assertEqual(self._doc()['late'], {'n': 1, 'hits': 1, 'days': dest.LATE_DAYS})

    def test_太舊嘅估計唔對返(self):
        self._tick(at(self.TODAY, 12))
        self.conn.near['UNK7'] = ['RJXA', 'RJXB']
        logged = self.TODAY - 1                         # UNK7 嗰行紀錄嘅日子
        self._tick(at(logged + dest.LATE_DAYS, 1, 5))
        self.assertEqual(self._doc()['late']['n'], 1)   # 啱啱 LATE_DAYS 日前：仲計
        self._tick(at(logged + dest.LATE_DAYS + 1, 1, 5))
        self.assertEqual(self._doc()['late']['n'], 0)

    def test_只睇近WINDOW_DAYS日(self):
        oldest = self.TODAY - dest.WINDOW_DAYS
        inside = self.conn.add('FAR1', fly(at(oldest, 0, 30), EASTBOUND))
        outside = self.conn.add('FAR1', fly(at(oldest - 1, 23, 30), ((-100, 20), (-80, 23)), minutes=1))
        self._tick(at(self.TODAY, 12))
        estimates = self._doc()['estimates']
        self.assertIn(inside, estimates)
        self.assertNotIn(outside, estimates)
        self.assertEqual(self._doc()['targets'], 36)
        # 紀錄按日子排（事後對返靠呢個次序認「最近一次」），唔係按 DB 回嘅次序
        log = runtime.read_jsonl(self.dir / 'dest-log.jsonl')
        self.assertEqual(log[0]['key'], inside)
        self.assertEqual([(r['date'], r['key']) for r in log], sorted((r['date'], r['key']) for r in log))

    def test_冇估計嘅日子都當記咗(self):
        self._tick(at(self.TODAY, 12))
        self._tick(at(self.TODAY + 1, 1, 5))            # 記 TODAY（兩行）
        self._tick(at(self.TODAY + 2, 1, 5))            # TODAY+1 冇班次：冇嘢記，但呢日當記咗
        self.assertEqual(self._doc()['logged_through'], health.day_name(self.TODAY + 1))
        late = self.conn.add('FAR3', fly(at(self.TODAY + 1, 5), EASTBOUND))     # 事後先出現嘅 pass
        failed, events = self._tick(at(self.TODAY + 3, 1, 5))
        self.assertEqual(events[0]['logged'], 0)
        self.assertNotIn(late, [r['key'] for r in runtime.read_jsonl(self.dir / 'dest-log.jsonl')])

    def test_未完結嘅pass唔估_亦唔做樣本(self):
        now = at(self.TODAY, 12)
        # 最後一次見到係 SETTLE 之前先當完結：差一秒都未算
        settled = self.conn.add('FAR3', fly(now - dest.SETTLE - 10 * MIN, EASTBOUND))
        flying = self.conn.add('FAR4', fly(now - dest.SETTLE - 10 * MIN + 1, EASTBOUND))
        sample = self.conn.add(f'{AIRLINES[0]}1', descend(now - 25 * MIN), routed=True)
        self._tick(now)
        doc = self._doc()
        self.assertEqual(doc['estimates'][settled], ['na', 'route'])
        self.assertNotIn(flying, doc['estimates'])
        self.assertEqual((doc['targets'], doc['track_check']['samples']), (36, 100 + 34))
        self._tick(now + HOUR)
        doc = self._doc()
        self.assertEqual(doc['estimates'][flying], ['na', 'route'])
        self.assertEqual((doc['targets'], doc['track_check']['samples']), (37, 101 + 35))
        self.assertNotIn(sample, doc['estimates'])

    def test_同一架機幾個pass_位置各歸各(self):
        day = self.TODAY - 1
        # 同一架機：朝早一程 VRS 有遠航線（向東），夜晚一程冇人識（向南落緊）；兩程之間仲有幾個唔屬於任何 pass 嘅位置
        evening = self.conn.add('UNK5', descend(at(day, 18)), icao='abc123')
        morning = self.conn.add('FAR3', fly(at(day, 8), EASTBOUND), icao='abc123')
        self.conn.raw += [(stamp(at(day, 12, minute)), 'abc123', *spot(300, 300 - minute), 20000, 180)
                          for minute in range(5)]
        # 第一個 pass 之前都有位置（嗰陣未有呼號，冇入 pass）：唔可以當咗係最後一個 pass 嘅
        self.conn.raw += [(stamp(at(day, 6, minute)), 'abc123', *spot(-300 + minute, 200), 30000, 90)
                          for minute in range(5)]
        # 另一架機嘅 pass 冇位置，但同一時間有第二架機喺度飛：唔可以攞錯
        blind = self.conn.add('UNK6', [], start=at(day, 18))
        self._tick(at(self.TODAY, 12))
        estimates = self._doc()['estimates']
        self.assertEqual(estimates[morning], ['na', 'route'])
        self.assertEqual(estimates[evening], ['jp_other', 'track'])
        self.assertNotIn(blind, estimates)
        # pass 嘅頭尾兩個位置都計在內（first_seen、last_seen 嗰一刻）
        with mock.patch.object(dest, 'MIN_POS', 11):
            self._tick(at(self.TODAY, 13))
        self.assertEqual(self._doc()['estimates'][evening], ['jp_other', 'track'])
        with mock.patch.object(dest, 'MIN_POS', 12):
            self._tick(at(self.TODAY, 14))
        self.assertNotIn(evening, self._doc()['estimates'])

    def test_未設位置或者未有VRS資料就跳過(self):
        with mock.patch.object(runtime, 'receiver', return_value=None):
            failed, events = self._tick(at(self.TODAY, 12))
        self.assertEqual((failed, [e['event'] for e in events]), (0, ['tick']))
        self.assertEqual(events[0]['dest'], {'skipped': '未設接收機位置'})
        with mock.patch.object(runtime, 'VRS_DIR', self.vrs / 'missing'):
            failed, events = self._tick(at(self.TODAY, 12))
        self.assertEqual(events[0]['dest'], {'skipped': '未有 VRS 資料'})
        self.assertFalse((self.dir / 'dest.json').exists())
        self.assertFalse((self.dir / 'dest-log.jsonl').exists())

    def test_遠航線唔過關_標明退返查表(self):
        with mock.patch.object(dest, 'MIN_CHECK_N', 99):
            self._tick(at(self.TODAY, 12))
        doc = self._doc()
        self.assertTrue(doc['fallback'])
        self.assertIn('航跡查表', doc['fallback_reason'])
        self.assertEqual(doc['by_source'], {'route': 0, 'track': 1})

    def test_只讀VRS入面要用嘅呼號(self):
        # callsign_routes 有、但 pass 嗰行未寫入目的地嘅班次：有航線，唔使查 VRS
        self.conn.add(f'{AIRLINES[0]}1', descend(at(self.TODAY - 1, 7)))
        with mock.patch.object(vrs_routes, 'load_routes', wraps=vrs_routes.load_routes) as load:
            self._tick(at(self.TODAY, 12))
        self.assertEqual(load.call_args.kwargs['only'], {'FAR1', 'FAR2', 'FAR3', 'FAR4', 'UNK7', 'TOO9'})

    def test_輸出同log都冇位置(self):
        self._tick(at(self.TODAY, 12))
        written = self.out + ''.join(path.read_text(encoding='utf-8') for path in self.dir.iterdir()
                                     if path.is_file() and path.name != '.lock')
        coordinates = [RX[0], RX[1], *(value for pair in AIRPORTS.values() for value in pair)]
        for value in coordinates:
            self.assertNotIn(str(value), written)
            self.assertNotIn(f'{value:.2f}', written)
        self.assertEqual({path.name for path in self.dir.iterdir()} - {'.lock'}, {'dest.json', 'dest-log.jsonl'})

        def walk(value):
            if isinstance(value, dict):
                for item in value.values():
                    walk(item)
            elif isinstance(value, list):
                for item in value:
                    walk(item)
            else:
                self.assertNotIsInstance(value, float, value)       # 冇浮點數 = 冇座標、距離、方位
        walk(self._doc())
        for record in runtime.read_jsonl(self.dir / 'dest-log.jsonl'):
            self.assertLessEqual(set(record), {'date', 'key', 'callsign', 'region', 'source', 'seeded'})
        for line in self.out.splitlines():
            walk({k: v for k, v in json.loads(line).items() if k != 'seconds'})


if __name__ == '__main__':
    unittest.main()
