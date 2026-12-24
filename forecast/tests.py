"""forecast package 嘅 test：純 unittest，唔掂 DB、唔掂 Django（`manage.py test` 一樣會跑）。"""

import io
import json
import re
import tempfile
import unittest
from contextlib import redirect_stdout
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

from forecast import SCHEMA, backtest, health, runtime, tasks

MIN, HOUR, DAY = health.MIN, health.HOUR, health.DAY
BASE = 20000    # 隨便一個 JST 日序數做起點


def at(day, hour=0, minute=0):
    """JST 某日某時刻嘅 epoch 秒。"""
    return health.day_start(day) + hour * HOUR + minute * MIN


def daily(callsigns, days, keep=lambda day, t, i: True, every=2):
    """合成資料：每個呼號每日固定時刻（由 00:01 起每 `every` 分鐘一個）飛過一次，每次 10 分鐘。"""
    passes = []
    for day in days:
        for i in range(callsigns):
            first = at(day, 0, 1 + i * every)
            if keep(day, first, i):
                passes.append((f'CS{i:04d}', first, first + 10 * MIN, 10))
    return passes


class DayHelpersTests(unittest.TestCase):

    def test_JST日界(self):
        midnight = datetime(2026, 12, 24, 15, 0, tzinfo=timezone.utc).timestamp()   # 12-25 00:00 JST
        self.assertEqual(health.day_name(health.jday(midnight)), '2026-12-25')
        self.assertEqual(health.day_name(health.jday(midnight - 1)), '2026-12-24')
        self.assertEqual(health.day_start(health.jday(midnight)), midnight)
        self.assertEqual(health.day_from_name('2026-12-25'), health.jday(midnight))


class RegularsTests(unittest.TestCase):

    def test_每日每個呼號揀samples最多嗰個pass(self):
        passes = [('ANA1', at(BASE, 8), at(BASE, 8, 10), 3),
                  ('ANA1', at(BASE, 20), at(BASE, 20, 20), 9),
                  (None, at(BASE, 9), at(BASE, 9, 5), 50),
                  ('ANA1', at(BASE, 23, 55), at(BASE + 1, 0, 15), 4)]    # 中間時刻跨咗去第二日
        by_day = health.daily_minutes(passes)
        self.assertEqual(by_day[BASE], {'ANA1': 20 * 60 + 10})
        self.assertEqual(by_day[BASE + 1], {'ANA1': 5})

    def test_冇設呼號嘅機唔算一班機(self):
        passes = [('@@@@@@@@', at(BASE, 8), at(BASE, 8, 10), 30), ('JAL5', at(BASE, 9), at(BASE, 9, 10), 3)]
        self.assertEqual(list(health.daily_minutes(passes)[BASE]), ['JAL5'])

    def test_圓形中位數跨午夜唔會變正午(self):
        value = health.circular_median([23 * 60 + 50, 10, 23 * 60 + 55, 5])
        self.assertLess(min(value % 1440, 1440 - value % 1440), 10)
        self.assertAlmostEqual(health.circular_median([600, 610, 620]), 610)

    def test_參考日跳過壞日_壞日太多就唔跳(self):
        ref, fallback = health.reference_days(BASE, {BASE - 1, BASE - 3})
        self.assertFalse(fallback)
        self.assertEqual(len(ref), 14)
        self.assertEqual(ref[:3], [BASE - 2, BASE - 4, BASE - 5])
        # 28 日入面得 9 日唔係壞日：退返最近 14 日，連壞日都用
        good = {BASE - k for k in (1, 5, 6, 10, 12, 15, 20, 25, 28)}
        ref, fallback = health.reference_days(BASE, set(range(BASE - 28, BASE)) - good)
        self.assertTrue(fallback)
        self.assertEqual(ref, [BASE - k for k in range(1, 15)])

    def test_14日見10日先算常客(self):
        by_day = {}
        for k in range(1, 15):
            by_day[BASE - k] = {'ALWAYS': 600}
            if k <= 10:
                by_day[BASE - k]['TEN'] = 700
            if k <= 9:
                by_day[BASE - k]['NINE'] = 800
        baseline = health.build_regulars(BASE, by_day, set())
        self.assertTrue(baseline['ok'])
        self.assertEqual(baseline['need'], 10)
        self.assertEqual([r[0] for r in baseline['regulars']], ['ALWAYS', 'TEN'])
        self.assertEqual(baseline['regulars'][1], ['TEN', 700, round(10 / 14, 4)])

    def test_歷史未夠就唔ok(self):
        by_day = {BASE - k: {'A': 600} for k in range(1, 10)}
        self.assertFalse(health.build_regulars(BASE, by_day, set())['ok'])


class PassIndexTests(unittest.TestCase):

    def test_見到嘅定義(self):
        expected = at(BASE, 12)
        cases = (
            ((expected - 200 * MIN, expected - 91 * MIN), None),            # 預期前 91 分鐘已經完咗
            ((expected - 200 * MIN, expected - 90 * MIN), expected - 200 * MIN),
            ((expected + 180 * MIN, expected + 190 * MIN), expected + 180 * MIN),
            ((expected + 181 * MIN, expected + 190 * MIN), None),           # 預期後 181 分鐘先開始
        )
        for (first, last), want in cases:
            index = health.PassIndex([('A', first, last, 1)])
            self.assertEqual(index.seen_at('A', expected), want)
        self.assertIsNone(health.PassIndex([]).seen_at('A', expected))

    def test_新pass數同斷線(self):
        t = at(BASE, 10)
        index = health.PassIndex([('A', t, t + 10 * MIN, 1), ('B', t + 5 * MIN, t + 20 * MIN, 1),
                                  ('C', t + 80 * MIN, t + 90 * MIN, 1)])
        self.assertEqual(index.count_first(t, t + 80 * MIN), 2)             # (after, until]
        self.assertEqual(index.gaps, [(t + 20 * MIN, t + 80 * MIN)])
        self.assertEqual(index.gap_max(t, t + 90 * MIN), 60 * MIN)
        self.assertEqual(index.gap_max(t + 30 * MIN, t + 70 * MIN), 40 * MIN)   # 截到問嗰段
        self.assertEqual(index.gap_max(t - 30 * MIN, t + 10 * MIN), 30 * MIN)   # 第一個 pass 之前
        self.assertEqual(index.gap_max(t + 85 * MIN, t + 150 * MIN), 60 * MIN)  # 最後一個 pass 之後
        self.assertEqual(index.outage_seconds(t, t + 90 * MIN), 60 * MIN)
        self.assertEqual(index.outage_seconds(t + 40 * MIN, t + 90 * MIN), 0)   # 截完得 40 分鐘，唔算斷線
        self.assertEqual(health.PassIndex([]).gap_max(t, t + HOUR), HOUR)

    def test_流量參考跳過壞日同冇資料嘅日子(self):
        # 每個星期嘅 pass 時刻唔同（09:0k），睇得出用咗邊幾個星期
        passes = [('A', at(BASE - 7 * k, 9, k), at(BASE - 7 * k, 9, 30), 1) for k in (1, 2, 4, 5, 6)]
        index = health.PassIndex(passes)
        refs = health.volume_reference(BASE, index, bad_days={BASE - 14})
        # 上星期、4、5、6 星期前（2 星期前係壞日、3 星期前冇資料），全部移到今日嘅鐘
        self.assertEqual(refs, [[at(BASE, 9, k)] for k in (1, 4, 5, 6)])
        self.assertEqual(health.volume_reference(BASE, index, bad_days=set())[1], [at(BASE, 9, 2)])


class EvaluateTests(unittest.TestCase):

    def _setup(self, callsigns, now, seen=lambda i: True, every=2):
        regulars = [[f'CS{i:04d}', 1 + i * every, 1.0] for i in range(callsigns)]
        passes = daily(callsigns, [BASE], keep=lambda day, t, i: t <= now and seen(i), every=every)
        index = health.PassIndex(passes)
        return health.Expectations({BASE: regulars}, index), index

    def test_分數同寬限(self):
        now = at(BASE, 12)
        expectations, index = self._setup(600, now, seen=lambda i: i % 4 != 0)
        result = health.evaluate(now, expectations, index, [])
        self.assertEqual(result['window'], 120 * MIN)
        self.assertEqual(result['expected'], 60)            # 09:30 至 11:30 每 2 分鐘一個；最後 30 分鐘唔計
        self.assertEqual(result['seen'], 45)
        self.assertAlmostEqual(result['score'], 0.75)
        self.assertEqual(len(result['missing']), 15)
        self.assertIsNone(result['volume_ratio'])           # 冇參考

    def test_常客少就放大個窗_再唔夠就唔評估(self):
        now = at(BASE, 12)
        expectations, index = self._setup(144, now, every=10)       # 每 10 分鐘一個：2 小時得 12 個
        self.assertEqual(health.evaluate(now, expectations, index, [])['window'], 360 * MIN)
        expectations, index = self._setup(48, now, every=30)        # 6 小時都得 12 個
        result = health.evaluate(now, expectations, index, [])
        self.assertIsNone(result['score'])
        self.assertEqual(result['window'], 360 * MIN)

    def test_流量比用參考日中位數(self):
        now = at(BASE, 12)
        expectations, index = self._setup(600, now)
        refs = [[now - k * MIN for k in range(1, n + 1)] for n in (60, 40, 20)]
        result = health.evaluate(now, expectations, index, refs)
        self.assertEqual(result['passes_60m'], 30)
        self.assertEqual(result['passes_60m_ref'], 40)
        self.assertAlmostEqual(result['volume_ratio'], 0.75)
        self.assertIsNone(health.evaluate(now, expectations, index, refs[:1])['volume_ratio'])


def reading(score, ratio=0.5, gap=0):
    return {'score': score, 'volume_ratio': ratio, 'gap_max': gap, 'expected': 100.0, 'seen': 50,
            'window': 120 * MIN, 'passes_60m': 10, 'passes_60m_ref': 20, 'missing': []}


class StateMachineTests(unittest.TestCase):

    def _run(self, readings, state=None, start=None, step=5 * MIN):
        start = at(BASE, 9) if start is None else start
        shown = []
        for i, result in enumerate(readings):
            state, display = health.step_state(state, result, start + i * step)
            shown.append(display)
        return state, shown

    def test_低足45分鐘先轉degraded(self):
        state, shown = self._run([reading(0.5)] * 9)                # 40 分鐘
        self.assertEqual(state['level'], 'ok')
        state, shown = self._run([reading(0.5)] * 10)               # 45 分鐘
        self.assertEqual(state['level'], 'degraded')
        self.assertEqual(shown[-1], 'degraded')
        self.assertEqual(state['episode_started'], at(BASE, 9))     # 事故由開始低嗰刻計

    def test_中間有一次唔低就重新計(self):
        state, _ = self._run([reading(0.5)] * 6 + [reading(0.7)] + [reading(0.5)] * 9)
        self.assertEqual(state['level'], 'watch')                   # 一直低過 0.85，所以係 watch
        self.assertIsNone(state['episode_started'])

    def test_流量正常就唔算(self):
        state, _ = self._run([reading(0.5, ratio=0.9)] * 20)
        self.assertEqual(state['level'], 'watch')
        state, _ = self._run([reading(0.5, ratio=None)] * 10)       # 冇流量參考當符合
        self.assertEqual(state['level'], 'degraded')

    def test_回復要返到085持續45分鐘(self):
        degraded, _ = self._run([reading(0.5)] * 10)
        start = at(BASE, 10)
        state, _ = self._run([reading(0.84)] * 20, state=degraded, start=start)
        self.assertEqual(state['level'], 'degraded')
        state, _ = self._run([reading(0.9)] * 9, state=degraded, start=start)
        self.assertEqual(state['level'], 'degraded')
        state, shown = self._run([reading(0.9)] * 10, state=degraded, start=start)
        self.assertEqual((state['level'], shown[-1]), ('ok', 'ok'))
        self.assertIsNone(state['episode_started'])

    def test_斷線同樣本不足凍結狀態_時間唔計入(self):
        low = [reading(0.5)] * 5                                    # 低咗 20 分鐘
        for frozen, name in ((reading(0.0, gap=45 * MIN), 'outage'), (reading(None), 'insufficient'),
                             (None, 'unknown')):
            state, shown = self._run(low + [frozen] * 30 + [reading(0.5)] * 4)
            self.assertEqual(shown[5], name)
            self.assertEqual(state['level'], 'ok', name)            # 凍結咗 150 分鐘都唔當低咗咁耐
            state, _ = self._run(low + [frozen] * 30 + [reading(0.5)] * 6)
            self.assertEqual(state['level'], 'degraded', name)      # 凍結前 20 ＋凍結後 25 分鐘

    def test_tick斷咗超過20分鐘重新計(self):
        state, _ = self._run([reading(0.5)] * 9)
        state, _ = health.step_state(state, reading(0.5), at(BASE, 9, 40) + 25 * MIN)
        self.assertEqual(state['level'], 'ok')
        self.assertEqual(state['low_since'], at(BASE, 9, 40) + 25 * MIN)

    def test_watch(self):
        state, _ = self._run([reading(0.8, ratio=1.0)] * 10)
        self.assertEqual(state['level'], 'watch')
        state, _ = self._run([reading(0.9, ratio=1.0)] * 10, state=state, start=at(BASE, 10))
        self.assertEqual(state['level'], 'ok')


class DocumentTests(unittest.TestCase):

    def test_每日結算(self):
        t = at(BASE, 10)
        index = health.PassIndex([('A', at(BASE, 0), t, 1), ('B', t + 100 * MIN, at(BASE + 1, 0), 1)])
        self.assertEqual(health.close_day(BASE, 0, index),
                         {'date': health.day_name(BASE), 'degraded_min': 0, 'outage_min': 100, 'bad': False})
        self.assertTrue(health.close_day(BASE, 80 * MIN, index)['bad'])     # 差 80 ＋斷 100 分鐘
        records = [{'date': health.day_name(BASE), 'bad': True}, {'date': health.day_name(BASE + 1), 'bad': False}]
        self.assertEqual(health.bad_days(records), {BASE})

    def test_警報內文同走勢(self):
        now = at(BASE, 12)
        state = {**health.new_state(), 'level': 'degraded', 'since': now - 30 * MIN,
                 'episode_started': now - 75 * MIN, 'low_since': now - 75 * MIN}
        result = {**reading(0.54, ratio=0.58), 'expected': 113.2, 'seen': 61}
        doc = health.document(now, result, state, 'degraded', BASE)
        self.assertTrue(doc['alert']['active'])
        self.assertEqual(doc['alert']['message'],
                         '接收健康度低：過去 120 分鐘應見 113 架常客，只見 61 架（54%），流量係平時 58%，已持續 1 小時 15 分')
        self.assertEqual(doc['alert']['episode_id'], runtime.iso(now - 75 * MIN))
        self.assertEqual(doc['low_for_min'], 75)
        self.assertEqual(len(doc['history']), 1)
        # 5 分鐘後：未夠 15 分鐘唔加點；凍結緊就沿用上一個內文
        frozen = health.document(now + 5 * MIN, reading(None), state, 'insufficient', BASE, previous=doc)
        self.assertEqual(len(frozen['history']), 2)                 # 狀態變咗所以加一點
        self.assertEqual(frozen['alert']['message'], doc['alert']['message'])
        again = health.document(now + 10 * MIN, reading(None), state, 'insufficient', BASE, previous=frozen)
        self.assertEqual(len(again['history']), 2)
        later = health.document(now + 25 * HOUR, result, state, 'degraded', BASE, previous=again)
        self.assertEqual(len(later['history']), 1)                  # 24 小時前嘅點清走

    def test_冇事就冇警報_輸出冇座標(self):
        doc = health.document(at(BASE, 12), reading(0.97, ratio=1.0), health.new_state(), 'ok', BASE)
        self.assertEqual(doc['alert'], {'active': False, 'episode_id': None, 'started_at': None, 'message': None})
        self.assertFalse({'lat', 'lon'} & set(json.dumps(doc).replace('"', ' ').split()))


class ReplayTests(unittest.TestCase):
    """合成 40 日資料（720 個常客，每 2 分鐘一個）重播成條規則。"""

    def _replay(self, keep):
        passes = daily(720, range(BASE, BASE + 40), keep=keep)
        return backtest.run(passes, BASE + 30, BASE + 39, 5 * MIN)

    def test_正常日子零警報(self):
        result = self._replay(lambda day, t, i: True)
        self.assertEqual(result['episodes'], [])
        self.assertFalse(any(d['bad'] for d in result['days']))
        self.assertEqual(set(result['states']), {'ok'})

    def test_收得差會響_嗰日標做壞日(self):
        day = BASE + 35
        bad_from, bad_to = at(day, 8), at(day, 20)
        result = self._replay(lambda d, t, i: not (bad_from <= t < bad_to) or i % 4 == 0)
        self.assertEqual(len(result['episodes']), 1)
        episode = result['episodes'][0]
        # 08:00 開始得返四分一；窗入面過半數係差嘅時段先跌穿 0.6，再持續 45 分鐘
        self.assertTrue(at(day, 10) <= episode['start'] <= at(day, 10, 40), runtime.iso(episode['start']))
        self.assertTrue(at(day, 22) <= episode['end'] <= at(day, 23, 30), runtime.iso(episode['end']))
        self.assertLess(episode['min_score'], 0.3)
        self.assertEqual([d['date'] for d in result['days'] if d['bad']], [health.day_name(day)])

    def test_連續幾日收得差_基線唔會跟住縮(self):
        # 第 32 至 37 日成日得返四分一。壞日唔跳過嘅話，去到第 37 日嗰四分三呼號喺 14 個參考日
        # 入面得返 9 日見過，跌出常客，分數就會自己「回復」到 100%，但其實仲係收得差。
        poor = range(BASE + 32, BASE + 38)
        result = self._replay(lambda d, t, i: d not in poor or i % 4 == 0)
        self.assertEqual(len(result['episodes']), 1)
        episode = result['episodes'][0]
        self.assertEqual(health.jday(episode['start']), BASE + 32)
        self.assertGreaterEqual(episode['end'], at(BASE + 38))
        bad = {d['date'] for d in result['days'] if d['bad']}
        self.assertTrue({health.day_name(d) for d in poor} <= bad)

    def test_完全斷線唔響_交返畀舊規則(self):
        day = BASE + 35
        result = self._replay(lambda d, t, i: not (at(day, 12) <= t < at(day, 16)))
        self.assertEqual(result['episodes'], [])
        self.assertIn('outage', result['states'])
        self.assertEqual(len(result['outages']), 1)
        record = next(d for d in result['days'] if d['date'] == health.day_name(day))
        self.assertTrue(record['bad'])                              # 斷咗成四個鐘，唔做之後嘅參考
        self.assertEqual(record['degraded_min'], 0)


class FakeConn:
    """job 用到嘅最少介面：pass（`(呼號, first, last, samples[, icao])`）按 pass_date 篩；
    raw（`(seen_at, icao, alt_baro, raw_json)`）按 seen_at 範圍篩；`rules` 係已啟用嘅 callsign 類
    push 規則 `(label, 前綴字串)`；`routes` 係 `{呼號: (出發地, 目的地)}`。"""

    def __init__(self, passes, raw=(), rules=(), routes=None):
        self.raw = list(raw)
        self.rules = list(rules)
        self.routes = routes or {}
        self.rows = []
        for callsign, first, last, samples, *icao in passes:
            self.rows.append((callsign, datetime.fromtimestamp(first, timezone.utc).isoformat(),
                              datetime.fromtimestamp(last, timezone.utc).isoformat(), samples,
                              icao[0] if icao else None, health.day_name(health.jday(first))))
        self.closed = False

    def cursor(self):
        return self

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def execute(self, sql, params=None):
        assert 'IN ()' not in sql, sql         # MySQL 唔收空嘅 IN ()
        if 'sightings_raw' in sql:
            self.result = [row for row in self.raw if params[0] <= row[0] < params[1]]
        elif 'push_rules' in sql:
            self.result = list(self.rules)
        elif 'callsign_routes' in sql:
            self.result = [(callsign, *self.routes[callsign]) for callsign in params if callsign in self.routes]
        else:
            width = 5 if ', icao' in sql else 4
            self.result = [row[:width] for row in self.rows if row[5] >= params[0]]

    def fetchall(self):
        return self.result

    def close(self):
        self.closed = True


class TickTests(unittest.TestCase):

    def setUp(self):
        self.dir = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.conn = FakeConn(daily(720, range(BASE, BASE + 50)))
        self.enterContext(mock.patch.object(runtime, 'connect_ro', return_value=self.conn))
        # 估目的地要接收機位置同 VRS 資料：呢度唔畀佢讀部機真嗰份設定，等佢自己跳過（佢嘅 test 喺 tests_dest.py）
        self.enterContext(mock.patch.object(runtime, 'receiver', return_value=None))

    def _tick(self, now):
        with redirect_stdout(io.StringIO()) as out:
            failed = tasks.run_tick(now=now, ml_dir=self.dir)
        return failed, [json.loads(line) for line in out.getvalue().splitlines()]

    def test_第一次行會補返每日結算_之後逐日加(self):
        now = at(BASE + 45, 10)
        failed, events = self._tick(now)
        self.assertEqual(failed, 0)
        self.assertEqual([e['event'] for e in events],
                         ['days_seeded', 'baselines_built', 'traffic_built', 'winds_daily', 'passes_built', 'tick'])
        self.assertEqual(events[-1]['dest'], {'skipped': '未設接收機位置'})
        self.assertFalse((self.dir / 'dest.json').exists())
        doc = json.loads((self.dir / 'health.json').read_text(encoding='utf-8'))
        self.assertEqual((doc['schema'], doc['state'], doc['score']), (SCHEMA, 'ok', 1.0))
        self.assertEqual(doc['generated_at'], runtime.iso(now))
        self.assertEqual(doc['baseline_date'], health.day_name(BASE + 45))
        days = runtime.read_jsonl(self.dir / 'days.jsonl')
        self.assertEqual(len(days), tasks.SEED_DAYS)
        self.assertEqual(days[-1]['date'], health.day_name(BASE + 44))
        self.assertTrue(self.conn.closed)

        failed, events = self._tick(now + 5 * MIN)                   # 同一日：唔使再建基線
        self.assertEqual([e['event'] for e in events], ['tick'])
        failed, events = self._tick(at(BASE + 46, 0, 3))             # 跨日：結算尋日、建今日基線
        self.assertEqual([e['event'] for e in events],
                         ['day_closed', 'baselines_built', 'traffic_built', 'winds_daily', 'passes_built', 'tick'])
        days = runtime.read_jsonl(self.dir / 'days.jsonl')
        self.assertEqual((len(days), days[-1]['date']), (tasks.SEED_DAYS + 1, health.day_name(BASE + 45)))
        lines = runtime.read_jsonl(self.dir / f'health-{health.day_name(BASE + 45)[:7]}.jsonl')
        self.assertEqual([line['would_alert'] for line in lines][:2], [False, False])
        baselines = json.loads((self.dir / 'baselines.json').read_text(encoding='utf-8'))
        self.assertEqual(sorted(baselines['days']), [health.day_name(BASE + 45), health.day_name(BASE + 46)])

    def test_job停咗幾日_返嚟一次過補(self):
        self._tick(at(BASE + 44, 10))
        self._tick(at(BASE + 47, 10))
        days = runtime.read_jsonl(self.dir / 'days.jsonl')
        self.assertEqual([d['date'] for d in days[-3:]], [health.day_name(BASE + d) for d in (44, 45, 46)])

    def test_DB連唔到乜都唔寫(self):
        with mock.patch.object(runtime, 'connect_ro', side_effect=OSError('refused')):
            failed, events = self._tick(at(BASE + 45, 10))
        self.assertEqual(failed, 1)
        self.assertEqual(events[0]['event'], 'tick_failed')
        self.assertEqual([p.name for p in self.dir.iterdir()], ['.lock'])

    def test_工作出錯會記低_exit唔係0(self):
        with mock.patch.object(tasks, 'TASKS', (('health', mock.Mock(side_effect=ValueError('壞咗'))),)):
            failed, events = self._tick(at(BASE + 45, 10))
        self.assertEqual(failed, 1)
        self.assertEqual((events[0]['event'], events[0]['task']), ('task_failed', 'health'))
        self.assertIn('壞咗', events[0]['error'])


class RuntimeTests(unittest.TestCase):

    def setUp(self):
        self.dir = Path(self.enterContext(tempfile.TemporaryDirectory()))

    def test_原子寫檔_中途失敗保留舊檔(self):
        path = self.dir / 'a.json'
        runtime.write_json_atomic(path, {'名': '舊'})
        with self.assertRaises(TypeError):
            runtime.write_json_atomic(path, {'bad': object()})
        self.assertEqual(json.loads(path.read_text(encoding='utf-8')), {'名': '舊'})
        self.assertEqual([p.name for p in self.dir.iterdir()], ['a.json'])     # 冇留低暫存檔
        self.assertIn('舊', path.read_text(encoding='utf-8'))                  # 中文唔轉 \u

    def test_讀檔壞咗當冇(self):
        (self.dir / 'bad.json').write_text('{', encoding='utf-8')
        self.assertIsNone(runtime.read_json(self.dir / 'bad.json'))
        self.assertEqual(runtime.read_json(self.dir / 'none.json', default={}), {})
        runtime.append_jsonl(self.dir / 'a.jsonl', {'n': 1})
        with open(self.dir / 'a.jsonl', 'a', encoding='utf-8') as fh:
            fh.write('{"n": 2')                                                # 寫到一半停電
        self.assertEqual(runtime.read_jsonl(self.dir / 'a.jsonl'), [{'n': 1}])
        self.assertEqual(runtime.read_jsonl(self.dir / 'none.jsonl'), [])

    def test_同時間只准一個(self):
        with runtime.single_instance(self.dir) as first:
            self.assertTrue(first)
            with runtime.single_instance(self.dir) as second:
                self.assertFalse(second)
        with runtime.single_instance(self.dir) as again:
            self.assertTrue(again)


class NoHardcodedDatesTests(unittest.TestCase):
    """12 月嗰批離線 script 寫死咗班期季起始日同假期年份，過咗就靜靜哋錯；呢度唔准再有。"""

    def test_package入面冇寫死日期(self):
        pattern = re.compile(r'20\d\d-\d\d-\d\d|years=\[')
        for path in sorted(Path(health.__file__).parent.glob('*.py')):
            if path.name.startswith('tests'):
                continue
            hits = [line for line in path.read_text(encoding='utf-8').splitlines() if pattern.search(line)]
            self.assertEqual(hits, [], path.name)
