"""高空風（forecast/winds.py）同佢喺 tick 入面嘅行為。純 unittest，唔掂 DB。"""

import io
import json
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

from forecast import SCHEMA, health, runtime, tasks, winds
from forecast.tests import BASE, FakeConn, at

HOUR = health.HOUR


def obs(ts=0, icao='A', alt=34000, ws=100, wd=270, **extra):
    """一個合格嘅風觀測（要測唔合格就用 extra 改）。"""
    return winds.observation(ts, icao, alt, {'ws': ws, 'wd': wd, 'roll': 0.0, 'seen': 1.0, 'mach': 0.78,
                                             'oat': -50, **extra})


def layer(n, aircraft, alt=34000, ts=0, **extra):
    """同一層 `n` 個觀測，輪流分畀 `aircraft` 架機。"""
    return [obs(ts=ts, icao=f'AC{i % aircraft}', alt=alt, **extra) for i in range(n)]


class ObservationTests(unittest.TestCase):

    def test_品質篩選(self):
        self.assertIsNotNone(obs())
        self.assertIsNotNone(obs(roll=4.9))
        self.assertIsNotNone(obs(roll=-4.9))
        self.assertIsNone(obs(roll=5.0))                    # 轉緊彎：推算出嚟嘅風唔準
        self.assertIsNone(obs(roll=-7.2))
        self.assertIsNotNone(obs(roll=None))                # 冇 roll 照收
        self.assertIsNone(obs(seen=10.0))                   # 太耐冇更新
        self.assertIsNotNone(obs(seen=9.9))
        self.assertIsNone(obs(ws=251))
        self.assertIsNotNone(obs(ws=250))
        self.assertIsNone(obs(alt=1000))
        self.assertIsNone(obs(alt=None))                    # 地面（alt_baro 欄係 NULL）
        self.assertIsNone(obs(ws=None))
        self.assertIsNone(obs(wd=None))
        self.assertIsNone(obs(ws=True))
        self.assertIsNone(winds.observation(0, 'A', 34000, 'not json'))

    def test_風速風向都係0當冇資料(self):
        self.assertIsNone(obs(ws=0, wd=0))
        self.assertIsNotNone(obs(ws=0, wd=180))
        self.assertIsNotNone(obs(ws=3, wd=0))

    def test_分量係風嘅去向_氣溫要夠快先用(self):
        _ts, _icao, _alt, u, v, speed, temp = obs(ws=100, wd=270)        # 西風：吹向東
        self.assertAlmostEqual(u, 100)
        self.assertAlmostEqual(v, 0)
        self.assertEqual((speed, temp), (100, -50))
        self.assertAlmostEqual(obs(ws=50, wd=0)[4], -50)                  # 北風：吹向南
        self.assertIsNone(obs(mach=0.39)[6])
        self.assertIsNone(obs(mach=None)[6])
        self.assertEqual(obs(mach=0.4)[6], -50)


class ProfileTests(unittest.TestCase):

    def test_夠觀測兼夠機先出一層(self):
        self.assertEqual(winds.profile(layer(19, 19)), [])
        self.assertEqual(winds.profile(layer(20, 4)), [])               # 一架機話晒事唔得
        band = winds.profile(layer(20, 5))[0]
        self.assertEqual((band['alt_ft'], band['n'], band['n_aircraft'], band['speed_kt'], band['dir_deg']),
                         (34000, 20, 5, 100, 270))
        self.assertEqual((band['speed_p25'], band['speed_p75'], band['temp_c']), (100, 100, -50))

    def test_分層_二千呎一層_低到高(self):
        rows = layer(20, 5, alt=33999) + layer(20, 5, alt=34000) + layer(20, 5, alt=35999) + layer(20, 5, alt=12500)
        self.assertEqual([(b['alt_ft'], b['n']) for b in winds.profile(rows)], [(12000, 20), (32000, 20), (34000, 40)])

    def test_向量中位數_北風兩邊唔會變南風(self):
        rows = layer(10, 5, wd=350) + layer(10, 5, wd=10)
        band = winds.profile(rows)[0]
        self.assertIn(band['dir_deg'], (359, 0, 1))
        self.assertGreater(band['speed_kt'], 90)

    def test_四分位同氣溫(self):
        rows = [obs(icao=f'AC{i % 5}', ws=100 + i, mach=0.78 if i < 19 else 0.3) for i in range(20)]
        band = winds.profile(rows)[0]
        self.assertLess(band['speed_p25'], band['speed_kt'])
        self.assertGreater(band['speed_p75'], band['speed_kt'])
        self.assertIsNone(band['temp_c'])                               # 得 19 個氣溫：唔出

    def test_急流只睇二萬呎以上(self):
        bands = winds.profile(layer(20, 5, alt=18000, ws=200) + layer(20, 5, alt=20000, ws=80)
                              + layer(20, 5, alt=36000, ws=120, wd=240) + layer(20, 5, alt=38000, ws=90))
        self.assertEqual(winds.jet(bands), {'speed_kt': 120, 'alt_ft': 36000, 'dir_deg': 240})    # 最快，唔係最高
        self.assertEqual(winds.jet(bands[:2])['alt_ft'], 20000)                                    # 啱啱二萬呎都計
        self.assertIsNone(winds.jet(winds.profile(layer(20, 5, alt=18000))))
        self.assertIsNone(winds.jet([]))


class CurrentTests(unittest.TestCase):

    NOW = 100 * HOUR

    def _layers(self, count, age_h):
        rows = []
        for i in range(count):
            rows += layer(20, 5, alt=10000 + 2000 * i, ts=self.NOW - age_h * HOUR)
        return rows

    def test_六小時夠層數就用六小時(self):
        result = winds.current(self._layers(6, 1) + self._layers(9, 8), self.NOW)
        self.assertEqual((result['window_h'], len(result['bands']), result['quality']), (6, 6, 'ok'))
        self.assertEqual((result['n_obs'], result['n_aircraft'], result['stale']), (120, 5, False))
        self.assertEqual(result['latest'], self.NOW - HOUR)

    def test_夜晚機少_放大個窗(self):
        rows = self._layers(5, 1) + self._layers(8, 8)
        self.assertEqual(winds.current(rows, self.NOW)['window_h'], 12)
        rows = self._layers(5, 1) + self._layers(8, 20)
        result = winds.current(rows, self.NOW)
        self.assertEqual((result['window_h'], len(result['bands']), result['stale']), (24, 8, False))

    def test_全部唔夠_用最大個窗有嘅_標明(self):
        result = winds.current(self._layers(3, 5), self.NOW)
        self.assertEqual((result['window_h'], len(result['bands']), result['quality'], result['stale']),
                         (24, 3, 'sparse', True))                       # 最新觀測舊過 3 小時
        result = winds.current(self._layers(9, 30), self.NOW)           # 全部喺窗外
        self.assertEqual((result['bands'], result['jet'], result['quality'], result['latest'], result['stale']),
                         ([], None, 'none', None, True))

    def test_之後嘅觀測唔計(self):
        result = winds.current(self._layers(6, -1), self.NOW)           # `--now` 試舊資料：未來嘅 row 唔可以用
        self.assertEqual(result['n_obs'], 0)

    def test_每日紀錄(self):
        record = winds.daily_record(BASE, layer(20, 5, alt=36000, ws=150, wd=250) + layer(20, 5, alt=12000, ws=30))
        self.assertEqual(record, {'date': health.day_name(BASE), 'n_obs': 40, 'n_aircraft': 5, 'bands': 2,
                                  'jet_kt': 150, 'jet_alt_ft': 36000, 'jet_dir': 250})
        self.assertEqual(winds.daily_record(BASE, [])['jet_kt'], None)


def raw_rows(day_from, day_to, hours=(0, 9, 15, 21), layers=8, skip=()):
    """合成 raw：每日 `hours` 呢幾個鐘，每層 20 個觀測（5 架機）；另外有兩行壞嘅（JSON 壞咗、raw_json 係 NULL）。"""
    rows = []
    for day in range(day_from, day_to):
        if day in skip:
            continue
        for hour in hours:
            for band in range(layers):
                for i in range(20):
                    ts = at(day, hour, i)
                    rows.append((runtime.seen_bound(ts), f'AC{i % 5}', 20000.0 + 2000 * band,
                                 json.dumps({'ws': 100 + 10 * band, 'wd': 240, 'roll': 0.1, 'seen': 0.5,
                                             'mach': 0.8, 'oat': -40 - band})))
    for minute, raw in ((30, '{壞咗'), (31, None)):
        rows.append((runtime.seen_bound(at(day_to - 2, 9, minute)), 'BAD', 30000.0, raw))
    return rows


class WindsTickTests(unittest.TestCase):

    def setUp(self):
        self.dir = Path(self.enterContext(tempfile.TemporaryDirectory()))

    def _tick(self, raw, now):
        with mock.patch.object(runtime, 'connect_ro', return_value=FakeConn([], raw)), \
                redirect_stdout(io.StringIO()) as out:
            failed = tasks.run_tick(now=now, ml_dir=self.dir, only={'winds'})
        self.assertEqual(failed, 0, out.getvalue())
        return [json.loads(line) for line in out.getvalue().splitlines()]

    def _doc(self):
        return json.loads((self.dir / 'winds.json').read_text(encoding='utf-8'))

    def test_而家嘅剖面同每日紀錄(self):
        raw = raw_rows(BASE, BASE + 40, skip={BASE + 35})
        events = self._tick(raw, at(BASE + 39, 10))
        self.assertEqual([e['event'] for e in events], ['winds_daily', 'tick'])
        self.assertEqual(events[0]['days'], winds.DAILY_DAYS)
        doc = self._doc()
        self.assertEqual((doc['schema'], doc['model_version'], doc['quality'], doc['stale']),
                         (SCHEMA, winds.MODEL_VERSION, 'ok', False))
        self.assertEqual((doc['window']['hours'], doc['n_obs'], doc['n_aircraft'], len(doc['bands'])), (6, 160, 5, 8))
        self.assertEqual(doc['window'], {'from': runtime.iso(at(BASE + 39, 4)), 'to': runtime.iso(at(BASE + 39, 10)),
                                         'hours': 6})
        self.assertEqual(doc['latest'], runtime.iso(at(BASE + 39, 9, 19)))
        self.assertEqual(doc['jet'], {'speed_kt': 170, 'alt_ft': 34000, 'dir_deg': 240})
        self.assertEqual(doc['bands'][0], {'alt_ft': 20000, 'n': 20, 'n_aircraft': 5, 'speed_kt': 100, 'dir_deg': 240,
                                          'speed_p25': 100, 'speed_p75': 100, 'temp_c': -40})
        # 每日：近 28 日，唔包今日；冇資料嗰日照記（jet 係 null）
        self.assertEqual(len(doc['daily']), winds.DAILY_DAYS)
        self.assertEqual(doc['daily'][-1], {'date': health.day_name(BASE + 38), 'jet_kt': 170, 'jet_alt_ft': 34000,
                                            'n_obs': 640})
        empty = next(d for d in doc['daily'] if d['date'] == health.day_name(BASE + 35))
        self.assertEqual((empty['jet_kt'], empty['n_obs']), (None, 0))
        # 輸出冇任何位置
        self.assertFalse({'lat', 'lon', 'x', 'y'} & set(json.dumps(doc).replace('"', ' ').split()))

    def test_同一日唔重複記_跨日加一行(self):
        raw = raw_rows(BASE, BASE + 40)
        self._tick(raw, at(BASE + 38, 10))
        events = self._tick(raw, at(BASE + 38, 10, 5))
        self.assertEqual([e['event'] for e in events], ['tick'])
        self.assertEqual(events[0]['winds'], {'bands': 8, 'window_h': 6, 'jet_kt': 170})
        events = self._tick(raw, at(BASE + 39, 0, 3))
        self.assertEqual((events[0]['event'], events[0]['days']), ('winds_daily', 1))
        lines = runtime.read_jsonl(self.dir / 'winds-daily.jsonl')
        self.assertEqual((len(lines), lines[-1]['date']), (winds.DAILY_DAYS + 1, health.day_name(BASE + 38)))
        self.assertEqual(self._doc()['daily'][0]['date'], health.day_name(BASE + 39 - winds.DAILY_DAYS))

    def test_界線帶微秒_夜晚放大個窗(self):
        raw = raw_rows(BASE, BASE + 40, hours=(15,), layers=8)
        with mock.patch.object(FakeConn, 'execute', autospec=True, side_effect=FakeConn.execute) as execute:
            self._tick(raw, at(BASE + 39, 4))
        for call in execute.call_args_list:
            for bound in call.args[2]:
                self.assertRegex(bound, r'T\d\d:\d\d:\d\d\.\d{6}\+00:00$')
        doc = self._doc()
        self.assertEqual((doc['window']['hours'], len(doc['bands']), doc['stale']), (24, 8, True))
