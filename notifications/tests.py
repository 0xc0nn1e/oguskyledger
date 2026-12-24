"""notifications 純函數 test —— 全部 `SimpleTestCase`，唔掂 DB。

`PushRule(...)` 淨係起 instance 唔 save，所以唔會連 DB。
點解一定要 SimpleTestCase：見 `tracking/tests.py` 個 module docstring。
"""

import contextlib
import importlib
import io
import sys
import urllib.error
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

from django.test import SimpleTestCase

from notifications.models import PushRule


def _src_module(name):
    """import `src/` 入面嘅舊 stdlib module（push_rules / notifier），同 tracking/tests.py 一樣加 sys.path。"""
    src = str(Path(__file__).resolve().parent.parent / 'src')
    if src not in sys.path:
        sys.path.insert(0, src)
    return importlib.import_module(name)


def _rule(prefixes):
    """未 save 嘅 PushRule，淨係為咗行 prefix_list()。"""
    return PushRule(label='t', callsign_prefixes=prefixes, match_type='callsign')


class PrefixListTests(SimpleTestCase):
    """`PushRule.prefix_list()` —— push 比對同 watchlist 都靠佢拆前綴。"""

    def test_逗號拆開兼去空格(self):
        self.assertEqual(_rule('HKE, CPA ,ANA').prefix_list(), ['HKE', 'CPA', 'ANA'])

    def test_一律轉大楷(self):
        # /api/watch 寫入嗰陣已經 upper()，但 admin 可以打細楷落去，
        # 比對嗰邊淨係用大楷，所以 prefix_list 一定要自己 normalise。
        self.assertEqual(_rule('hke,780cb0').prefix_list(), ['HKE', '780CB0'])

    def test_單一值(self):
        self.assertEqual(_rule('HKE').prefix_list(), ['HKE'])

    def test_空值回空_list(self):
        for empty in ('', '   ', ',', ' , , '):
            self.assertEqual(_rule(empty).prefix_list(), [], msg=f'{empty!r} 應該回空 list')

    def test_尾隨逗號唔會整出空字串(self):
        # 出過空字串就大鑊：'' 會 match 到所有 callsign，變成無差別 push。
        self.assertEqual(_rule('HKE,').prefix_list(), ['HKE'])
        self.assertNotIn('', _rule('HKE,,CPA,').prefix_list())


class PushRuleMatchTests(SimpleTestCase):
    """`src/push_rules.py`：ingest 要知中咗邊類規則（軍機規則冇 registration 都照 push）。"""

    RULES = [('HK Express', 'callsign', ['HKE']), ('美軍機', 'military', ['US'])]

    def test_matched_rule_回成條_rule_match_rule_照回_label(self):
        push_rules = _src_module('push_rules')
        self.assertEqual(push_rules.matched_rule({'callsign': None, 'icao': 'ae07e1'}, self.RULES),
                         ('美軍機', 'military', ['US']))
        self.assertEqual(push_rules.match_rule({'callsign': 'HKE625', 'icao': '780cb0'}, self.RULES),
                         'HK Express')
        self.assertIsNone(push_rules.matched_rule({'callsign': 'ANA1', 'icao': '86ec12'}, self.RULES))

    def test_push_message_有_registration_同航線(self):
        msg = _src_module('push_rules').push_message(
            'HK Express', 'HKE625', '780cb0', 'B-LEL', 'Tokyo (HND)', 'Hong Kong (HKG)')
        self.assertEqual(msg, 'HK Express confirm: HKE625 | B-LEL | Tokyo (HND)>Hong Kong (HKG)\n'
                              'https://www.flightradar24.com/data/aircraft/b-lel')

    def test_push_message_軍機冇_registration_用_hex_唔加_FR24_link(self):
        push_message = _src_module('push_rules').push_message
        self.assertEqual(push_message('美軍機', 'RCH123', 'ae07e1', None, None, None),
                         '美軍機 confirm: RCH123 | AE07E1')
        # 冇 callsign：第一格已經係 hex，唔再重覆
        self.assertEqual(push_message('美軍機', None, 'ae07e1', None, None, None), '美軍機 confirm: AE07E1')

    def test_push_message_得一邊機場(self):
        msg = _src_module('push_rules').push_message('HK Express', 'HKE1', '780cb0', 'B-LEL',
                                                     None, 'Hong Kong (HKG)')
        self.assertEqual(msg.split('\n')[0], 'HK Express confirm: HKE1 | B-LEL | Hong Kong (HKG)')


class NotifierTests(SimpleTestCase):
    """`src/notifier.py`：簽名同 body 要同舊版 openssl + curl 一個 byte 都唔差，否則 server 驗唔到。"""

    # 假 secret；預期簽名係用 `openssl dgst -sha256 -hmac <假 secret> -binary | base64` 計出嚟
    SECRET = 'fake-secret-for-test'
    TS = '1700000000'
    NONCE = '00000000-0000-0000-0000-000000000000'
    MSG = '美軍機 confirm: AE07E1\nhttps://example.invalid/x'
    EXPECTED_SIG = 'El4nBs0s1sybeKyd6XdbX+cqSpag9dbZExynyXSRB1M='

    def test_簽名同_body_同舊版一致(self):
        notifier = _src_module('notifier')
        req = notifier.build_request(self.SECRET, self.MSG, ts=self.TS, nonce=self.NONCE)
        self.assertEqual(req.get_method(), 'POST')
        self.assertEqual(req.full_url, notifier.PUSH_URL)
        self.assertEqual(req.data, '{"msg":"美軍機 confirm: AE07E1\\nhttps://example.invalid/x"}'.encode())
        self.assertEqual(req.get_header('X-signature'), self.EXPECTED_SIG)
        self.assertEqual(req.get_header('X-timestamp'), self.TS)
        self.assertEqual(req.get_header('X-nonce'), self.NONCE)
        self.assertEqual(req.get_header('Content-type'), 'application/json')

    def test_唔再開_subprocess_secret_唔入_argv(self):
        notifier = _src_module('notifier')
        resp = mock.MagicMock(status=200)
        resp.__enter__.return_value = resp
        with mock.patch('subprocess.run') as run, mock.patch('subprocess.Popen') as popen, \
                mock.patch.object(notifier._OPENER, 'open', return_value=resp):
            self.assertEqual(notifier.send_push(self.SECRET, 'x'), 200)
        run.assert_not_called()
        popen.assert_not_called()

    def test_HTTP_錯誤回_status_網絡錯誤回_None(self):
        notifier = _src_module('notifier')
        err = urllib.error.HTTPError(notifier.PUSH_URL, 401, 'Unauthorized', {}, None)
        with mock.patch.object(notifier._OPENER, 'open', side_effect=err):
            self.assertEqual(notifier.send_push(self.SECRET, 'x'), 401)
        with mock.patch.object(notifier._OPENER, 'open', side_effect=urllib.error.URLError('down')), \
                mock.patch('builtins.print'):
            self.assertIsNone(notifier.send_push(self.SECRET, 'x'))

    def test_timeout_可以由_caller_縮短(self):
        # ingest.py 成個 step 得 30 秒，唔可以俾一個 push 食晒 15 秒
        notifier = _src_module('notifier')
        resp = mock.MagicMock(status=200)
        resp.__enter__.return_value = resp
        with mock.patch.object(notifier._OPENER, 'open', return_value=resp) as opened:
            notifier.send_push(self.SECRET, 'x')
            self.assertEqual(opened.call_args.kwargs['timeout'], notifier.TIMEOUT)
            notifier.send_push(self.SECRET, 'x', timeout=8)
            self.assertEqual(opened.call_args.kwargs['timeout'], 8)


NOW = datetime(2026, 12, 24, 3, 0, 0, tzinfo=timezone.utc)   # JST 12:00


def _ago(seconds):
    return (NOW - timedelta(seconds=seconds)).isoformat()


class PushStateTests(SimpleTestCase):
    """`push_rules.push_state()` / `reg_wait_over()`：幾時可以 push、幾時要等。"""

    def test_今日_JST_推過就唔再推_尋日嘅唔計(self):
        push_state = _src_module('push_rules').push_state
        # JST 12-24 00:00:01 同 12-23 23:59:59：日界係 JST，唔係 UTC
        self.assertEqual(push_state(NOW, '2026-12-23T15:00:01+00:00', None, 0), (True, 0, 0.0))
        self.assertEqual(push_state(NOW, '2026-12-23T14:59:59+00:00', None, 0), (False, 0, 0.0))

    def test_失敗之後隔耐啲再試_唔係衰三次就收工(self):
        push_state = _src_module('push_rules').push_state
        self.assertEqual(push_state(NOW, None, _ago(30), 1), (False, 1, 20.0))    # 第 1 次後等 50 秒
        self.assertEqual(push_state(NOW, None, _ago(60), 1), (False, 1, 0.0))     # 下一輪就試得
        self.assertEqual(push_state(NOW, None, _ago(240), 3), (False, 3, 50.0))   # 第 3 次後等 290 秒
        self.assertEqual(push_state(NOW, None, _ago(1200), 7), (False, 7, 590.0))  # 之後每 30 分鐘
        # 尋日（JST）嘅失敗唔計：跨日由 0 開始
        self.assertEqual(push_state(NOW, None, '2026-12-23T14:00:00+00:00', 8), (False, 0, 0.0))

    def test_壞資料當冇_冇時區當_UTC(self):
        push_state = _src_module('push_rules').push_state
        self.assertEqual(push_state(NOW, 'garbage', 'x', 'y'), (False, 0, 0.0))
        self.assertEqual(push_state(NOW, None, '2026-12-24T02:59:00', 2), (False, 2, 50.0))

    def test_等登記號碼有上限(self):
        push_rules = _src_module('push_rules')
        self.assertFalse(push_rules.reg_wait_over(None, NOW))
        self.assertFalse(push_rules.reg_wait_over(_ago(120), NOW))
        self.assertTrue(push_rules.reg_wait_over(_ago(push_rules.REG_WAIT_SECONDS), NOW))


class _FakeCursor:
    """淨係識 ingest.py push 階段用到嗰幾句 SQL；每句都記低，test 用嚟對次序。"""

    def __init__(self, db):
        self.db = db
        self._rows = []

    def execute(self, sql, params=()):
        sql = ' '.join(sql.split())
        params = tuple(params)
        self.db.statements.append((sql, params))
        if sql.startswith('SELECT label, match_type'):
            rows = self.db.rules
        elif 'information_schema.COLUMNS' in sql:
            rows = [(1,)]
        elif sql.startswith("SHOW TABLES LIKE 'callsign_routes'"):
            rows = [('callsign_routes',)] if self.db.routes is not None else []
        elif 'FROM aircraft_registry_cache WHERE icao' in sql:
            rows = [self.db.registry[params[0]]] if params[0] in self.db.registry else []
        elif 'FROM callsign_routes WHERE callsign' in sql:
            rows = [self.db.routes[params[0]]] if params[0] in (self.db.routes or {}) else []
        elif sql.startswith('SELECT MIN(seen_at) FROM sightings_raw'):
            rows = [(self.db.first_seen.get(params[0]),)]
        else:
            rows = []
        self._rows = list(rows)

    def fetchone(self):
        return self._rows.pop(0) if self._rows else None

    def fetchall(self):
        rows, self._rows = self._rows, []
        return rows


class _FakeDb:
    def __init__(self, registry=None, routes=None, first_seen=None, rules=None):
        # registry row：(registration, aircraft_type, operator_country, notified_at, failed_at, fail_count)
        self.registry = registry or {}
        self.routes = routes
        self.first_seen = first_seen or {}
        self.rules = rules or [('HK Express', 'callsign', 'HKE,UO')]
        self.statements = []
        self.closed = False

    def cursor(self):
        return _FakeCursor(self)

    def commit(self):
        self.statements.append(('COMMIT', ()))

    def close(self):
        self.closed = True

    def sql(self, prefix):
        return [(s, p) for s, p in self.statements if s.startswith(prefix)]


class IngestPushTests(SimpleTestCase):
    """`src/ingest.py` 嘅 push 階段（假 DB、假 push server）。"""

    ROUTES = {'HKE625': ('Tokyo (HND)', 'Hong Kong (HKG)')}

    def _push(self, db, seen, status=200, elapsed=1.0):
        ingest = _src_module('ingest')
        with mock.patch.object(ingest, 'send_push', return_value=status) as send, \
                mock.patch.object(ingest.time, 'monotonic', return_value=ingest._STARTED + elapsed), \
                contextlib.redirect_stdout(io.StringIO()) as out:
            ingest.push_matches(db, seen, NOW, 'fake-secret')
        return send, out.getvalue()

    def test_航線用_callsign_routes_唔用_registry_舊值(self):
        db = _FakeDb(registry={'780cb0': ('B-LEL', 'A321', '香港', None, None, 0)}, routes=self.ROUTES)
        send, _ = self._push(db, [('780cb0', 'HKE0625'), ('86ec12', 'ANA1')])   # 前導零照認
        send.assert_called_once()
        self.assertEqual(send.call_args.args[1],
                         'HK Express confirm: HKE0625 | B-LEL | Tokyo (HND)>Hong Kong (HKG)\n'
                         'https://www.flightradar24.com/data/aircraft/b-lel')
        self.assertFalse(any('from_airport' in s for s, _ in db.sql('SELECT registration')),
                         msg='唔可以再讀 registry 嘅機身級 from/to')
        (_, logged), = db.sql('INSERT INTO push_log')
        self.assertEqual(logged[5:], ('Tokyo (HND)>Hong Kong (HKG)', 200, 1))
        # 送完即刻 commit dedup state：之後成個 step 俾人殺都唔會推多次
        self.assertEqual([s[:6] for s, _ in db.statements[-2:]], ['UPDATE', 'COMMIT'])
        self.assertIn('hke_notified_at = %s', db.statements[-2][0])

    def test_VRS_冇嗰個_callsign_就唔寫航線(self):
        db = _FakeDb(registry={'780cb0': ('B-LEL', 'A321', '香港', None, None, 0)}, routes={})
        send, _ = self._push(db, [('780cb0', 'HKE999')])
        self.assertEqual(send.call_args.args[1].split('\n')[0], 'HK Express confirm: HKE999 | B-LEL')

    def test_冇登記號碼_等夠時間就用_hex_推(self):
        registry = {'7892b0': (None, None, None, None, None, 0)}
        db = _FakeDb(registry=registry, routes={}, first_seen={'7892b0': _ago(60)})
        send, out = self._push(db, [('7892b0', 'HKE890')])
        send.assert_not_called()
        self.assertIn('push_hke_wait_reg', out)

        db = _FakeDb(registry=registry, routes={}, first_seen={'7892b0': _ago(180)})
        send, _ = self._push(db, [('7892b0', 'HKE890')])
        self.assertEqual(send.call_args.args[1], 'HK Express confirm: HKE890 | 7892B0')
        self.assertEqual(len(db.sql('UPDATE aircraft_registry_cache SET hke_notified_at')), 1)

    def test_registry_未有_row_唔推_否則冇_dedup_會每分鐘推(self):
        db = _FakeDb(registry={}, routes={}, first_seen={'7892b0': _ago(3600)})
        send, out = self._push(db, [('7892b0', 'HKE890')])
        send.assert_not_called()
        self.assertIn('push_hke_wait_reg', out)

    def test_今日推過_或者啱啱先失敗過_都唔送(self):
        for row in (('B-LEL', None, None, _ago(3600), None, 0),      # 今日推過
                    ('B-LEL', None, None, None, _ago(10), 1),        # 10 秒前先失敗，未夠鐘
                    ('B-LEL', None, None, None, _ago(3600), 8)):     # 今日已經試夠 8 次
            db = _FakeDb(registry={'780cb0': row}, routes=self.ROUTES)
            send, _ = self._push(db, [('780cb0', 'HKE625')])
            send.assert_not_called()
            self.assertEqual(db.sql('UPDATE'), [], msg=f'{row!r}')

    def test_送唔到記低次數_唔寫已通知(self):
        db = _FakeDb(registry={'780cb0': ('B-LEL', None, None, None, _ago(120), 1)}, routes=self.ROUTES)
        send, out = self._push(db, [('780cb0', 'HKE625')], status=None)
        send.assert_called_once()
        (sql, params), = db.sql('UPDATE')
        self.assertIn('hke_push_fail_count = %s', sql)
        self.assertNotIn('hke_notified_at', sql)
        self.assertEqual(params[1:], (2, '780cb0'))
        self.assertEqual(db.statements[-1][0], 'COMMIT')
        self.assertIn('push_hke_failed', out)

    def test_趕唔切_30_秒死線就留返下一輪(self):
        db = _FakeDb(registry={'780cb0': ('B-LEL', None, None, None, None, 0)}, routes=self.ROUTES)
        send, out = self._push(db, [('780cb0', 'HKE625')], elapsed=13)
        send.assert_not_called()
        self.assertIn('push_hke_deferred', out)
        self.assertEqual(db.sql('UPDATE'), [])

    def test_軍機規則冇登記都即刻推(self):
        db = _FakeDb(registry={'ae07e1': (None, None, None, None, None, 0)}, routes={},
                     rules=[('美軍機', 'military', 'US')], first_seen={'ae07e1': _ago(0)})
        send, _ = self._push(db, [('ae07e1', None)])
        self.assertEqual(send.call_args.args[1], '美軍機 confirm: AE07E1')

    def _ingest_once(self, db, **patches):
        ingest = _src_module('ingest')
        payload = {'aircraft': [{'hex': '780CB0', 'flight': 'HKE625 ', 'alt_baro': 36000, 'gs': 450}]}
        err = io.StringIO()
        with mock.patch.object(ingest, 'fetch_aircraft', return_value=payload), \
                mock.patch.object(ingest, 'connect', return_value=db), \
                mock.patch.dict(ingest.CONFIG, {'push': {'secret': 'fake-secret'}}), \
                contextlib.redirect_stdout(io.StringIO()) as out, contextlib.redirect_stderr(err):
            with contextlib.ExitStack() as stack:
                for name, value in patches.items():
                    stack.enter_context(mock.patch.object(ingest, name, value))
                ingest.ingest_once()
        return out.getvalue(), err.getvalue()

    def test_raw_一定_commit_咗先送_push(self):
        db = _FakeDb(registry={'780cb0': ('B-LEL', None, None, None, None, 0)}, routes=self.ROUTES)
        at_send = []

        def fake_send(secret, msg, timeout=None):
            at_send.append([s[:25] for s, _ in db.statements])
            return 200

        out, _ = self._ingest_once(db, send_push=fake_send)
        self.assertEqual(len(at_send), 1)
        seen_sql = at_send[0]
        self.assertLess(seen_sql.index('INSERT INTO sightings_raw'), seen_sql.index('COMMIT'),
                        msg='送 push 嗰陣 raw 仲未 commit')
        self.assertIn('"inserted_rows": 1', out)
        self.assertTrue(db.closed)

    def test_push_階段出事唔會令成個_step_報錯(self):
        db = _FakeDb()
        out, err = self._ingest_once(db, push_matches=mock.Mock(side_effect=RuntimeError('boom')))
        self.assertEqual(len(db.sql('INSERT INTO sightings_raw')), 1)
        self.assertIn(('COMMIT', ()), db.statements)
        self.assertIn('push_error', out)
        self.assertIn('PUSH ERROR', err)
        self.assertTrue(db.closed)
