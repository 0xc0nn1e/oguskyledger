"""forecast job 喺 Django 嗰邊嘅接駁：讀 `data/ml/*.json`、健康檢查推唔推。全部 SimpleTestCase。

job 本身（規則、狀態機、回測）嘅 test 喺 `forecast/tests.py`。
"""

import json
import os
import tempfile
from datetime import datetime, timedelta, timezone
from io import StringIO
from pathlib import Path
from unittest import mock

from django.test import SimpleTestCase

from forecast import SCHEMA
from tracking.management.commands import healthcheck_alert
from tracking.services import forecast_cache

NOW = datetime(2026, 12, 24, 3, 0, tzinfo=timezone.utc)      # 12:00 JST
ON = {'forecast': {'enabled': True, 'reception_alert': True}}
SHADOW = {'forecast': {'enabled': True}}
PUBLISHED = {'forecast': {'enabled': True, 'dest': {'publish': True}}}


def health_doc(minutes_old=2, **extra):
    generated = (NOW - timedelta(minutes=minutes_old)).strftime('%Y-%m-%dT%H:%M:%SZ')
    return {'schema': SCHEMA, 'generated_at': generated, 'state': 'ok', 'level': 'ok', 'score': 0.97,
            'missing': ['ANA1'], 'alert': {'active': False, 'message': None}, **extra}


class ForecastCacheTests(SimpleTestCase):

    def setUp(self):
        self.dir = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(mock.patch.object(forecast_cache, 'ML_DIR', self.dir))
        self.enterContext(mock.patch.dict(forecast_cache._MEMORY, clear=True))

    def _write(self, doc, name='health.json'):
        path = self.dir / name
        path.write_text(doc if isinstance(doc, str) else json.dumps(doc), encoding='utf-8')
        return path

    def test_新鮮就回_其餘當冇資料(self):
        self.assertIsNone(forecast_cache.get('health', NOW))                    # 未生成
        self._write(health_doc())
        self.assertEqual(forecast_cache.get('health', NOW)['score'], 0.97)
        for bad in ('{', '[]', json.dumps({'schema': SCHEMA}), json.dumps(health_doc(schema=SCHEMA + 1)),
                    json.dumps(health_doc(minutes_old=21))):
            with self.subTest(doc=bad[:40]):
                path = self._write(bad)
                os.utime(path, ns=(1, len(bad)))                                 # 逼佢重新讀
                self.assertIsNone(forecast_cache.get('health', NOW))
        with self.assertRaises(forecast_cache.ForecastUnavailable) as ctx:
            forecast_cache.load('health', NOW)
        self.assertAlmostEqual(ctx.exception.age_min, 21)

    def test_檔冇變就唔使再parse(self):
        self._write(health_doc())
        with mock.patch.object(forecast_cache.json, 'loads', wraps=json.loads) as loads:
            forecast_cache.get('health', NOW)
            forecast_cache.get('health', NOW)
        self.assertEqual(loads.call_count, 1)
        # 同一份檔擺耐咗一樣會過期（mtime 冇變，但 generated_at 舊咗）
        self.assertIsNone(forecast_cache.get('health', NOW + timedelta(minutes=30)))

    def test_每份輸出有自己嘅期限(self):
        self._write(health_doc(minutes_old=30), 'traffic.json')     # 流量預測一日先變一次：30 分鐘都仲用得
        self.assertIsNotNone(forecast_cache.get('traffic', NOW))
        self.assertIsNone(forecast_cache.get('traffic', NOW + timedelta(minutes=31)))
        self._write(health_doc(minutes_old=30))
        self.assertIsNone(forecast_cache.get('health', NOW))
        self._write(health_doc(minutes_old=59), 'winds.json')       # 風係幾個鐘嘅中位數：一個鐘內都仲用得
        self.assertIsNotNone(forecast_cache.get('winds', NOW))
        self.assertIsNone(forecast_cache.get('winds', NOW + timedelta(minutes=2)))
        self._write(health_doc(minutes_old=19), 'pass-forecast.json')    # 有「已飛過／未見」狀態：同健康度一樣緊
        self.assertIsNotNone(forecast_cache.get('passes', NOW))
        self.assertIsNone(forecast_cache.get('passes', NOW + timedelta(minutes=2)))

    def test_未登入冇未見常客名單(self):
        doc = health_doc()
        self.assertNotIn('missing', forecast_cache.public_health(doc, False))
        self.assertEqual(forecast_cache.public_health(doc, True), doc)
        self.assertIn('missing', doc)
        self.assertIsNone(forecast_cache.public_health(None, False))

    def test_未登入冇飛過預告(self):
        doc = {'schema': SCHEMA, 'items': [{'callsign': 'HKE890'}], 'rules': ['HK Express']}
        self.assertIsNone(forecast_cache.public_passes(doc, False))
        self.assertIs(forecast_cache.public_passes(doc, True), doc)
        self.assertIsNone(forecast_cache.public_passes(None, True))

    def test_估目的地_期限寬到一日(self):
        self._write(health_doc(minutes_old=25 * 60), 'dest.json')       # 一個鐘先重建一次，估嘅係已經飛過嘅班次
        self.assertIsNotNone(forecast_cache.get('dest', NOW))
        self.assertIsNone(forecast_cache.get('dest', NOW + timedelta(minutes=61)))

    def test_估目的地_未公開就登入先睇到(self):
        self._write({**health_doc(), 'estimates': {'k': ['na', 'route']}}, 'dest.json')
        for config in ({}, SHADOW, {'forecast': {'dest': {}}}, {'forecast': {'dest': {'publish': False}}},
                       {'forecast': None}, {'forecast': {'dest': None}}):
            self.assertFalse(forecast_cache.dest_published(config), config)
        self.assertTrue(forecast_cache.dest_published(PUBLISHED))
        with mock.patch.object(forecast_cache, 'get', wraps=forecast_cache.get) as get:
            self.assertEqual(forecast_cache.visible_dest(SHADOW, False, NOW), (None, False))
            get.assert_not_called()                                     # 未公開又未登入：連檔都唔讀
        doc, published = forecast_cache.visible_dest(SHADOW, True, NOW)
        self.assertEqual((doc['estimates'], published), ({'k': ['na', 'route']}, False))
        doc, published = forecast_cache.visible_dest(PUBLISHED, False, NOW)
        self.assertEqual((doc['estimates'], published), ({'k': ['na', 'route']}, True))
        (self.dir / 'dest.json').unlink()
        self.assertEqual(forecast_cache.visible_dest(PUBLISHED, True, NOW), (None, True))

    def test_估目的地摘要_冇逐個pass嘅估計(self):
        doc = {'schema': SCHEMA, 'targets': 3, 'estimates': {'k': ['na', 'route']}, 'built_hour': 5,
               'day': '2026-12-24', 'logged_through': '2026-12-23'}
        self.assertEqual(forecast_cache.dest_summary(doc, False),
                         {'schema': SCHEMA, 'targets': 3, 'published': False})
        self.assertTrue(forecast_cache.dest_summary(doc, True)['published'])
        self.assertIsNone(forecast_cache.dest_summary(None, True))
        self.assertIn('estimates', doc)                                 # cache 入面嗰份冇俾人改

    def test_估計只加喺冇目的地嘅行_唔掂to_airport(self):
        first = '2026-12-23T01:02:03.000004+00:00'
        doc = {'estimates': {f'86ec12|{first}': ['na', 'route'], '86ec12|routed': ['cn', 'track'],
                             'aaaaaa|other': ['korea', 'track']}}
        rows = [{'first_seen': first, 'to_airport': None}, {'first_seen': 'routed', 'to_airport': 'Seoul (ICN)'},
                {'first_seen': 'other', 'to_airport': None}, {'to_airport': ''}]
        before = [dict(row) for row in rows]
        self.assertEqual(forecast_cache.add_dest_estimates(rows, ' 86EC12 ', doc), 1)
        self.assertEqual(rows[0], {**before[0], 'dest_est': {'region': 'na', 'source': 'route'}})
        self.assertEqual(rows[1:], before[1:])                          # 有真航線嗰行、第二架機嘅估計：唔掂
        for empty in (None, {}, {'estimates': None}):
            self.assertEqual(forecast_cache.add_dest_estimates([dict(before[0])], '86ec12', empty), 0)
        self.assertEqual(forecast_cache.add_dest_estimates([dict(before[0])], None, doc), 0)

    def test_設定預設全部關(self):
        self.assertEqual(forecast_cache.forecast_settings({}), {'enabled': False, 'reception_alert': False})
        self.assertEqual(forecast_cache.forecast_settings(SHADOW), {'enabled': True, 'reception_alert': False})

    def test_警報_冇開就唔查(self):
        self.assertEqual(forecast_cache.reception_problem({}, NOW), (None, None))   # 連個檔都冇都唔嗌

    def test_警報_job停咗(self):
        reception, job = forecast_cache.reception_problem(ON, NOW)
        self.assertIsNone(reception)
        self.assertIn('forecast job 停咗', job)
        self._write(health_doc(minutes_old=30))             # 過咗期但未夠一個鐘：當冇資料，唔嗌
        self.assertEqual(forecast_cache.reception_problem(ON, NOW), (None, None))
        self._write(health_doc(minutes_old=95))
        reception, job = forecast_cache.reception_problem(ON, NOW)
        self.assertIsNone(reception)
        self.assertIn('95 分鐘冇更新', job)

    def test_警報_收訊差要開咗推送先回(self):
        message = '接收健康度低：過去 120 分鐘應見 113 架常客，只見 61 架（54%）'
        self._write(health_doc(level='degraded', alert={'active': True, 'message': message}))
        self.assertEqual(forecast_cache.reception_problem(ON, NOW), (message, None))
        self.assertEqual(forecast_cache.reception_problem(SHADOW, NOW), (None, None))       # 影子模式
        self._write(health_doc())
        self.assertEqual(forecast_cache.reception_problem(ON, NOW + timedelta(seconds=1)), (None, None))


class ReceptionAlertTests(SimpleTestCase):
    """`healthcheck_alert` 幾時處理接收健康度警報，同埋回復通知。"""

    def test_靜音時段同feed警報響緊都唔處理(self):
        def jst(hour, minute=0):
            return datetime(2026, 12, 24, hour, minute, tzinfo=healthcheck_alert.JST)

        due = healthcheck_alert._reception_check_due
        self.assertTrue(due(jst(12), False))
        self.assertFalse(due(jst(12), True))                # feed 警報已經講緊同一件事
        self.assertFalse(due(jst(0), False))
        self.assertFalse(due(jst(6, 59), False))
        self.assertTrue(due(jst(7), False))
        self.assertTrue(due(jst(23, 59), False))
        self.assertFalse(due(datetime(2026, 12, 23, 15, 30, tzinfo=timezone.utc), False))    # UTC 15:30 = JST 00:30

    def test_解除會推一次回復通知(self):
        command = healthcheck_alert.Command(stdout=StringIO())
        state = {}
        with mock.patch.object(healthcheck_alert, '_send', return_value=200) as send:
            command._flag_alert(state, 'reception', None, 1000.0, 24, recovered='✓ 解除')
            send.assert_not_called()                        # 本身冇事：唔好亂推「解除」
            command._flag_alert(state, 'reception', '接收健康度低', 1000.0, 24, recovered='✓ 解除')
            send.assert_called_once_with('ALERT · 接收健康度低')
            command._flag_alert(state, 'reception', None, 2000.0, 24, recovered='✓ 解除')
            self.assertEqual(send.call_args_list[-1].args, ('✓ 解除',))
            self.assertEqual(send.call_count, 2)
            self.assertEqual(state, {})
            command._flag_alert(state, 'backup', '備份太舊', 3000.0, 24)
            command._flag_alert(state, 'backup', None, 4000.0, 24)      # 其他警報照舊冇回復通知
            self.assertEqual(send.call_count, 3)
