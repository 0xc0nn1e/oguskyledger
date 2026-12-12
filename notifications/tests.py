"""notifications 純函數 test —— 全部 `SimpleTestCase`，唔掂 DB。

`PushRule(...)` 淨係起 instance 唔 save，所以唔會連 DB。
點解一定要 SimpleTestCase：見 `tracking/tests.py` 個 module docstring。
"""

import importlib
import sys
import urllib.error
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
