"""`scripts/external_watchdog.py` 嘅 test：喺另一部機行嘅外部監察。唔會真係上網。"""

import importlib.util
import io
import json
import re
import tempfile
import urllib.error
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

from django.test import SimpleTestCase

from src import notifier

SCRIPT = Path(__file__).resolve().parent.parent / 'scripts' / 'external_watchdog.py'


def load_script():
    spec = importlib.util.spec_from_file_location('external_watchdog', SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


watchdog = load_script()
NOW = 1_800_000_000.0


class FakeOpener:
    def __init__(self, status=200, body=b'{"status": "ok"}', error=None):
        self.status, self.body, self.error = status, body, error
        self.requests = []

    def open(self, request, timeout=None):
        self.requests.append((request, timeout))
        if self.error:
            raise self.error
        response = mock.MagicMock()
        response.__enter__.return_value = mock.Mock(status=self.status, read=lambda size=-1: self.body)
        return response


class WatchdogCheckTests(SimpleTestCase):
    def test_200_而且_status_ok_先當正常(self):
        opener = FakeOpener(body=b'{"status": "ok", "db": "ok", "receiver": "stale"}')
        self.assertEqual(watchdog.check('http://mac.test/api/health', opener=opener), (True, 'ok'))
        request, timeout = opener.requests[0]
        self.assertEqual((request.full_url, timeout), ('http://mac.test/api/health', watchdog.TIMEOUT))
        self.assertEqual(request.get_header('User-agent'), watchdog.USER_AGENT)

    def test_各種唔正常(self):
        cases = [
            (FakeOpener(body=b'{"status": "error", "db": "down"}'), 'status=error'),
            (FakeOpener(body=b'<html>502 Bad Gateway</html>'), '回應唔係 JSON'),
            (FakeOpener(body=b'[1, 2]'), '回應唔係 JSON'),
            (FakeOpener(body=b'{}'), 'status=None'),
            (FakeOpener(status=204, body=b''), 'HTTP 204'),
            (FakeOpener(error=urllib.error.HTTPError('u', 503, 'down', {}, None)), 'HTTP 503'),
            (FakeOpener(error=urllib.error.URLError('refused')), '連唔到（URLError）'),
            (FakeOpener(error=TimeoutError()), '連唔到（TimeoutError）'),
        ]
        for opener, detail in cases:
            with self.subTest(detail=detail):
                self.assertEqual(watchdog.check('http://mac.test/api/health', opener=opener), (False, detail))


class WatchdogStepTests(SimpleTestCase):
    def _fail(self, state, now, **kwargs):
        return watchdog.step(state, False, 'HTTP 503', now, 'mac', **kwargs)

    def test_連續兩次先通知_之後隔六個鐘再提(self):
        sent, unsent, message = self._fail({}, NOW)
        self.assertIsNone(message)
        self.assertEqual(sent, {'fails': 1, 'down_since': NOW, 'alerted_at': None})
        self.assertEqual(sent, unsent)

        sent, unsent, message = self._fail(sent, NOW + 300)
        self.assertEqual(message, 'ALERT · plane-history 外部監察：mac 連續 2 次冇回應（HTTP 503），'
                         f'由 {watchdog.clock(NOW)} 開始')
        self.assertEqual(sent, {'fails': 2, 'down_since': NOW, 'alerted_at': NOW + 300})
        self.assertEqual(unsent, {'fails': 2, 'down_since': NOW, 'alerted_at': None})   # 送唔到：下次再試

        again = self._fail(unsent, NOW + 600)
        self.assertIn('連續 3 次', again[2])

        quiet = self._fail(sent, NOW + 600)
        self.assertEqual(quiet, ({'fails': 3, 'down_since': NOW, 'alerted_at': NOW + 300},) * 2 + (None,))
        # 啱啱六個鐘再提；差一秒都唔提
        self.assertIsNone(self._fail(sent, NOW + 300 + 6 * 3600 - 1)[2])
        later = self._fail(sent, NOW + 300 + 6 * 3600)
        self.assertIn('連續 3 次', later[2])
        self.assertEqual(later[0]['alerted_at'], NOW + 300 + 6 * 3600)
        self.assertEqual(later[0]['down_since'], NOW)

    def test_門檻同間隔可以改(self):
        self.assertIsNotNone(self._fail({}, NOW, fail_after=1)[2])
        state = {'fails': 2, 'down_since': NOW, 'alerted_at': None}
        self.assertIsNone(self._fail(state, NOW, fail_after=4)[2])
        self.assertIsNotNone(self._fail(state, NOW, fail_after=3)[2])
        alerted = {'fails': 5, 'down_since': NOW, 'alerted_at': NOW}
        self.assertIsNone(self._fail(alerted, NOW + 3599, repeat_hours=1)[2])
        self.assertIsNotNone(self._fail(alerted, NOW + 3600, repeat_hours=1)[2])

    def test_好返通知一次_冇通知過就靜靜清(self):
        clear = {'fails': 0, 'down_since': None, 'alerted_at': None}
        # 失敗一次未到門檻就好返：唔出聲
        self.assertEqual(watchdog.step({'fails': 1, 'down_since': NOW, 'alerted_at': None}, True, 'ok',
                                       NOW + 300, 'mac'), (clear, clear, None))
        self.assertEqual(watchdog.step({}, True, 'ok', NOW, 'mac'), (clear, clear, None))
        alerted = {'fails': 9, 'down_since': NOW, 'alerted_at': NOW + 300}
        sent, unsent, message = watchdog.step(alerted, True, 'ok', NOW + 2700, 'mac')
        self.assertEqual(message, 'plane-history 外部監察：mac 回復正常（停咗約 45 分鐘）')
        self.assertEqual(sent, clear)
        # 「回復」送唔到：留住 alerted_at，下次正常再試
        self.assertEqual(unsent, {'fails': 0, 'down_since': NOW, 'alerted_at': NOW + 300})
        retry = watchdog.step(unsent, True, 'ok', NOW + 3000, 'mac')
        self.assertEqual(retry[2], 'plane-history 外部監察：mac 回復正常（停咗約 50 分鐘）')


class WatchdogRunTests(SimpleTestCase):
    TARGETS = [('mac', 'http://mac.test/api/health'), ('public', 'https://site.test/api/health')]

    def test_每個_target_各自計_送唔到下次再試(self):
        answers = {'http://mac.test/api/health': (False, 'HTTP 503'),
                   'https://site.test/api/health': (True, 'ok')}
        sent = []

        def notify(message):
            sent.append(message)
            return len(sent) > 1   # 第一次送唔到

        state, results = watchdog.run_once(self.TARGETS, {}, notify, NOW, 2, 6, checker=answers.get)
        self.assertEqual(sent, [])
        self.assertEqual(results, [{'name': 'mac', 'ok': False, 'detail': 'HTTP 503'},
                                   {'name': 'public', 'ok': True, 'detail': 'ok'}])
        state, results = watchdog.run_once(self.TARGETS, state, notify, NOW + 300, 2, 6, checker=answers.get)
        self.assertEqual((len(sent), results[0]['sent']), (1, False))
        self.assertIsNone(state['mac']['alerted_at'])
        state, results = watchdog.run_once(self.TARGETS, state, notify, NOW + 600, 2, 6, checker=answers.get)
        self.assertEqual((len(sent), results[0]['sent'], state['mac']['alerted_at']), (2, True, NOW + 600))
        self.assertNotIn('message', results[1])
        self.assertEqual(state['public'], {'fails': 0, 'down_since': None, 'alerted_at': None})
        # 唔通知（dry-run）：有通知文字但冇 sent，state 當送唔到
        state, results = watchdog.run_once(self.TARGETS, {'mac': {'fails': 1, 'down_since': NOW}}, None,
                                           NOW + 300, 2, 6, checker=answers.get)
        self.assertIn('message', results[0])
        self.assertNotIn('sent', results[0])
        self.assertIsNone(state['mac']['alerted_at'])

    def _main(self, *argv, check=(False, '連唔到（URLError）'), push=True):
        out, err = io.StringIO(), io.StringIO()
        # 真嘅 opener 換走：就算漏咗 patch 都唔會真係上網
        with mock.patch.object(watchdog, 'check', return_value=check) as checker, \
                mock.patch.object(watchdog, 'send_push', return_value=push) as send, \
                mock.patch.object(watchdog, '_OPENER', mock.Mock(open=mock.Mock(side_effect=AssertionError))), \
                redirect_stdout(out), redirect_stderr(err):
            code = watchdog.main(list(argv))
        self.assertEqual(checker.call_count, sum(arg == '--url' for arg in argv))
        return code, out.getvalue(), err.getvalue(), send

    def test_main_記住上次_secret_唔會印出嚟(self):
        with tempfile.TemporaryDirectory() as d:
            secret = Path(d) / 'secret'
            secret.write_text('not-the-real-secret\n', encoding='utf-8')
            state = Path(d) / 'state.json'
            argv = ('--url', 'mac=http://mac.test/api/health', '--state-file', str(state),
                    '--push-secret-file', str(secret))
            code, out, _, send = self._main(*argv)
            self.assertEqual((code, send.call_count), (0, 0))
            self.assertEqual(json.loads(state.read_text(encoding='utf-8'))['mac']['fails'], 1)
            code, out, _, send = self._main(*argv)
            self.assertEqual(send.call_count, 1)
            self.assertEqual(send.call_args[0][0], 'not-the-real-secret')
            self.assertIn('連續 2 次冇回應', send.call_args[0][1])
            self.assertEqual(send.call_args[0][2], notifier.PUSH_URL)
            line = json.loads(out)
            self.assertEqual((line['dry_run'], line['results'][0]['sent']), (False, True))
            self.assertNotIn('not-the-real-secret', out + state.read_text(encoding='utf-8'))
            # 好返：通知一次，state 清返
            code, out, _, send = self._main(*argv, check=(True, 'ok'))
            self.assertIn('回復正常', send.call_args[0][1])
            self.assertEqual(json.loads(state.read_text(encoding='utf-8'))['mac'],
                             {'fails': 0, 'down_since': None, 'alerted_at': None})
            self.assertEqual([p.name for p in Path(d).iterdir() if p.name.startswith('.')], [])

    def test_dry_run_唔通知唔改_state(self):
        with tempfile.TemporaryDirectory() as d:
            state = Path(d) / 'state.json'
            state.write_text('{"mac": {"fails": 1, "down_since": 1.0, "alerted_at": null}}', encoding='utf-8')
            code, out, _, send = self._main('--url', 'mac=http://mac.test/api/health', '--state-file',
                                            str(state), '--dry-run')
            self.assertEqual((code, send.call_count), (0, 0))
            self.assertIn('連續 2 次冇回應', json.loads(out)['results'][0]['message'])
            self.assertEqual(json.loads(state.read_text(encoding='utf-8'))['mac']['fails'], 1)

    def test_本機通知指令_通知文字做最後一個_argument(self):
        calls = []

        def run(argv, timeout=None):
            calls.append(argv)
            return mock.Mock(returncode=0 if 'ok' in argv[0] else 1)

        self.assertTrue(watchdog.run_command('notify-ok --to "the admins"', '有 空格 嘅通知', run=run))
        self.assertEqual(calls[0], ['notify-ok', '--to', 'the admins', '有 空格 嘅通知'])
        self.assertFalse(watchdog.run_command('notify-bad', 'x', run=run))
        self.assertFalse(watchdog.run_command('notify-ok "冇收尾嘅引號', 'x', run=run))
        self.assertFalse(watchdog.run_command('notify-ok', 'x', run=mock.Mock(side_effect=OSError('冇呢個指令'))))

    def test_參數錯就非零(self):
        with tempfile.TemporaryDirectory() as d:
            empty = Path(d) / 'empty'
            empty.write_text('\n', encoding='utf-8')
            state = ('--state-file', str(Path(d) / 'state.json'))
            url = ('--url', 'mac=http://mac.test/api/health')
            for argv in ((*url, *state),                                     # 冇通知嘅路
                         (*url, *state, '--push-secret-file', str(empty)),   # secret 檔係空
                         (*url, *state, '--push-secret-file', str(Path(d) / 'nope')),
                         (*url, *url, *state, '--dry-run'),                  # 名重複
                         ('--url', 'http://mac.test/api/health', *state, '--dry-run'),   # 冇名
                         ('--url', 'mac=ftp://mac.test/', *state, '--dry-run'),
                         (*url, *state, '--dry-run', '--fail-after', '0'),
                         (*url, *state, '--dry-run', '--repeat-hours', '0'),
                         (*state, '--dry-run')):
                with self.subTest(argv=argv), self.assertRaises(SystemExit) as caught:
                    self._main(*argv)
                self.assertEqual(caught.exception.code, 2)
            self.assertFalse((Path(d) / 'state.json').exists())

    def test_state_檔壞咗當冇(self):
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / 'state.json'
            self.assertEqual(watchdog.load_state(path), {})
            path.write_text('[1]', encoding='utf-8')
            self.assertEqual(watchdog.load_state(path), {})
            path.write_text('{壞', encoding='utf-8')
            self.assertEqual(watchdog.load_state(path), {})
            watchdog.save_state(path, {'mac': {'fails': 2}})
            self.assertEqual(watchdog.load_state(path), {'mac': {'fails': 2}})


class WatchdogPushTests(SimpleTestCase):
    def test_簽名同_notifier_一樣(self):
        self.assertEqual(watchdog.PUSH_URL, notifier.PUSH_URL)
        for secret, ts, nonce, body in (('s3cret', '1800000000', 'n-1', '{"msg":"ALERT · 中文"}'),
                                        ('另一個 secret', '1', '', '{}')):
            self.assertEqual(watchdog.sign(secret, ts, nonce, body), notifier.sign(secret, ts, nonce, body))

    def test_push_嘅_request_同_notifier_同一個格式(self):
        opener = FakeOpener(status=200, body=b'')
        with mock.patch.object(watchdog.time, 'time', return_value=NOW), \
                mock.patch.object(watchdog.uuid, 'uuid4', return_value='nonce-1'):
            self.assertTrue(watchdog.send_push('s3cret', '外部監察：中文', 'https://push.test/push', opener=opener))
        request = opener.requests[0][0]
        expected = notifier.build_request('s3cret', '外部監察：中文', ts=str(int(NOW)), nonce='nonce-1')
        self.assertEqual(request.data, expected.data)
        self.assertEqual(request.full_url, 'https://push.test/push')
        for header in ('X-timestamp', 'X-nonce', 'X-signature', 'Content-type', 'User-agent'):
            self.assertEqual(request.get_header(header), expected.get_header(header), header)
        self.assertNotIn('s3cret', request.data.decode('utf-8') + json.dumps(dict(request.header_items())))
        self.assertFalse(watchdog.send_push('s', 'm', opener=FakeOpener(status=500)))
        self.assertFalse(watchdog.send_push('s', 'm', opener=FakeOpener(error=urllib.error.URLError('x'))))

    def test_script_獨立_唔靠呢個_repo_亦冇寫死內網位址(self):
        text = SCRIPT.read_text(encoding='utf-8')
        # 抄一個檔去另一部機就用得：唔可以 import 呢個 project 嘅嘢
        imports = re.findall(r'^(?:from|import)\s+([\w.]+)', text, re.M)
        self.assertEqual(sorted(set(imports) - {
            'argparse', 'base64', 'hashlib', 'hmac', 'json', 'os', 'shlex', 'subprocess', 'sys', 'tempfile',
            'time', 'urllib.error', 'urllib.request', 'uuid'}), [])
        self.assertIsNone(re.search(r'\b(?:10|127|192\.168|172\.(?:1[6-9]|2\d|3[01]))\.\d+\.\d+', text))
        # 另一部機嘅 Python 可能好舊：唔用 f-string 同 walrus
        self.assertNotIn(':=', text)
        self.assertIsNone(re.search(r"""\bf['"]""", text))
