"""經 Ignite 登入（web/ignite.py）嘅 test —— 全部 `SimpleTestCase`，唔掂 DB，唔出外網。

`FakeIgnite` 喺 requests 嘅 transport 層接住所有對外 request（discovery、JWKS、token endpoint），
ID token 用即場整嘅 RSA key 簽；Authlib 同 requests 行嘅係真 code。登入成功之後嘅 session 用
signed cookie（唔使 DB），開 user 嗰步（get_or_create / save）用 mock 頂住。

呢度所有 test 都自己釘死設定（開 Ignite 定係本機密碼），唔理呢部機嘅 config.json 填咗乜。
"""

import base64
import hashlib
import json
import time
from types import SimpleNamespace
from unittest import mock
from urllib.parse import parse_qsl, urlsplit

import requests
from django.conf import settings
from django.contrib.auth import authenticate
from django.contrib.auth.models import User
from django.core import signing
from django.test import Client, RequestFactory, SimpleTestCase, override_settings
from django.urls import reverse
from joserfc import jwt
from joserfc.jwk import OctKey, RSAKey

from planehistory import settings as project_settings
from web import ignite

ISSUER = 'https://ignite.example.test'
CLIENT_ID = 'plane-history-test'
CLIENT_SECRET = 'test-client-secret'   # 假值，淨係 test 用
REDIRECT_URI = 'http://testserver/auth/callback'
SUB = '0b54c1c2-6f0e-4a6e-9d53-3f6f1f0b7a11'
KID = 'test-key'

_KEY = RSAKey.generate_key(2048, parameters={'kid': KID})
_OTHER_KEY = RSAKey.generate_key(2048, parameters={'kid': KID})   # 同一個 kid，唔同條 key

_CACHES = {
    'default': {'BACKEND': 'django.core.cache.backends.locmem.LocMemCache'},
    'login-throttle': {'BACKEND': 'django.core.cache.backends.locmem.LocMemCache',
                       'LOCATION': 'login-throttle-ignite-tests'},
}
IGNITE_ON = {
    'IGNITE': {'issuer': ISSUER, 'client_id': CLIENT_ID, 'client_secret': CLIENT_SECRET,
               'redirect_uri': REDIRECT_URI, 'allowed_roles': ('admin',)},
    'IGNITE_ENABLED': True,
    'AUTHENTICATION_BACKENDS': project_settings._auth_backends(True),
    'SESSION_ENGINE': 'django.contrib.sessions.backends.signed_cookies',
    'CACHES': _CACHES,
}
PASSWORD_LOGIN = {
    'IGNITE': project_settings._ignite_settings(None),
    'IGNITE_ENABLED': False,
    'AUTHENTICATION_BACKENDS': project_settings._auth_backends(False),
    'CACHES': _CACHES,
}


def _json_response(request, status, payload):
    response = requests.Response()
    response.status_code = status
    response._content = json.dumps(payload).encode('utf-8')
    response.headers['Content-Type'] = 'application/json'
    response.url = request.url
    response.request = request
    return response


class FakeIgnite:
    """頂替 `requests.adapters.HTTPAdapter.send`：扮 Ignite 嘅 discovery、JWKS 同 token endpoint。"""

    def __init__(self):
        self.calls = []
        self.error = None      # 設咗就所有 request 都 raise 佢（扮連唔到）
        self.token = (400, {'error': 'invalid_grant'})
        self.jwks = {'keys': [_KEY.as_dict(private=False)]}
        self.metadata = {
            'issuer': ISSUER,
            'authorization_endpoint': f'{ISSUER}/oauth2/authorize',
            'token_endpoint': f'{ISSUER}/oauth2/token',
            'jwks_uri': f'{ISSUER}/oauth2/jwks',
            'response_types_supported': ['code'],
            'subject_types_supported': ['public'],
            'id_token_signing_alg_values_supported': ['RS256'],
            'token_endpoint_auth_methods_supported': ['client_secret_basic', 'none'],
            'code_challenge_methods_supported': ['S256'],
        }

    def send(self, _adapter, request, **kwargs):
        path = urlsplit(request.url).path
        self.calls.append(SimpleNamespace(
            method=request.method, url=request.url, path=path, headers=dict(request.headers),
            body=request.body, timeout=kwargs.get('timeout'), proxies=kwargs.get('proxies')))
        if self.error is not None:
            raise self.error
        if not request.url.startswith(ISSUER + '/'):
            raise AssertionError(f'test 唔應該連去 {request.url}')
        if path == '/.well-known/openid-configuration':
            return _json_response(request, 200, self.metadata)
        if path == '/oauth2/jwks':
            return _json_response(request, 200, self.jwks)
        if path == '/oauth2/token':
            return _json_response(request, *self.token)
        return _json_response(request, 404, {'error': 'not_found'})

    def paths(self):
        return [call.path for call in self.calls]


@override_settings(**IGNITE_ON)
class IgniteTestCase(SimpleTestCase):
    """開咗 Ignite 嘅設定 + 假 Ignite + 假 user（唔掂 DB）。"""

    def setUp(self):
        ignite._clients.clear()
        self.addCleanup(ignite._clients.clear)
        self.op = FakeIgnite()
        self._patch(mock.patch('requests.adapters.HTTPAdapter.send', autospec=True,
                               side_effect=self.op.send))
        self.user = User(pk=42, username=ignite.USERNAME_PREFIX + SUB)
        self.get_or_create = self._patch(mock.patch.object(
            User._default_manager, 'get_or_create', return_value=(self.user, True)))
        self.save = self._patch(mock.patch.object(User, 'save', autospec=True))

    def _patch(self, patcher):
        started = patcher.start()
        self.addCleanup(patcher.stop)
        return started

    def start(self, client=None, **post):
        """撳「用 Ignite 登入」：回去 Ignite 嗰條 URL 嘅 query 參數。"""
        response = (client or self.client).post('/auth/login', post)
        self.assertEqual(response.status_code, 302)
        target = urlsplit(response['Location'])
        self.assertEqual(f'{target.scheme}://{target.netloc}{target.path}', f'{ISSUER}/oauth2/authorize')
        return dict(parse_qsl(target.query))

    def id_token(self, params, key=_KEY, alg='RS256', kid=KID, **claims):
        """假 Ignite 出嘅 ID token。`claims` 入面值係 None 即係抽走嗰個 claim。"""
        now = int(time.time())
        payload = {'iss': ISSUER, 'sub': SUB, 'aud': CLIENT_ID, 'iat': now, 'exp': now + 600,
                   'auth_time': now, 'amr': ['pwd', 'otp'], 'sid': 'sid-1',
                   'nonce': params['nonce'], 'role': 'admin'}
        payload.update(claims)
        payload = {name: value for name, value in payload.items() if value is not None}
        return jwt.encode({'alg': alg, 'kid': kid}, payload, key, algorithms=[alg])

    def finish(self, params, id_token=None, client=None, **query):
        """由 Ignite 返嚟：假 token endpoint 回 `id_token`，然後打 /auth/callback。"""
        if id_token is not None:
            self.op.token = (200, {'access_token': 'access-1', 'token_type': 'Bearer',
                                   'expires_in': 600, 'id_token': id_token})
        query = {'code': 'code-1', 'state': params['state'], **query}
        return (client or self.client).get('/auth/callback', query)

    def flow(self, client=None):
        """登入途中嗰個 cookie 入面嘅嘢；冇、或者已經清走就係 {}。"""
        morsel = (client or self.client).cookies.get(ignite.FLOW_COOKIE)
        if morsel is None or not morsel.value:
            return {}
        return signing.loads(morsel.value, salt=ignite.FLOW_SALT)

    def assertBackToLogin(self, response, reason, client=None):
        self.assertEqual(response.status_code, 302)
        self.assertEqual(response['Location'], f'/accounts/login/?auth_error={reason}')
        self.assertNotIn('_auth_user_id', (client or self.client).session)


class StartTests(IgniteTestCase):
    def test_去_Ignite_嘅_URL_帶齊_PKCE_state_nonce(self):
        params = self.start()
        self.assertEqual(params['response_type'], 'code')
        self.assertEqual(params['client_id'], CLIENT_ID)
        self.assertEqual(params['redirect_uri'], REDIRECT_URI)
        self.assertEqual(params['scope'], 'openid role')
        self.assertEqual(params['code_challenge_method'], 'S256')
        for name in ('state', 'nonce', 'code_challenge'):
            self.assertGreaterEqual(len(params[name]), 20, name)
        self.assertNotIn('client_secret', params)
        # 每次登入都係新嘅 state / nonce / PKCE
        again = self.start()
        for name in ('state', 'nonce', 'code_challenge'):
            self.assertNotEqual(params[name], again[name], name)

    def test_discovery_攞一次就留住_對外_request_有_timeout_唔讀系統_proxy(self):
        self.start()
        self.start()
        self.assertEqual(self.op.paths(), ['/.well-known/openid-configuration'])
        call = self.op.calls[0]
        self.assertEqual(call.timeout, ignite.HTTP_TIMEOUT)
        self.assertFalse(call.proxies)
        self.assertNotIn('Authorization', call.headers)

    def test_淨係收_POST_而且要_CSRF(self):
        self.assertEqual(self.client.get('/auth/login').status_code, 405)
        strict = Client(enforce_csrf_checks=True)
        with self.assertLogs('django.security.csrf', 'WARNING'):
            self.assertEqual(strict.post('/auth/login').status_code, 403)
        self.assertEqual(self.op.calls, [])

    def test_連唔到_Ignite_返登入頁_唔會爆(self):
        self.op.error = requests.ConnectionError('connection refused')
        with self.assertLogs('web.ignite', 'ERROR'):
            response = self.client.post('/auth/login')
        self.assertBackToLogin(response, 'unavailable')
        # 冇記住失敗：Ignite 返嚟之後下一次就得
        self.op.error = None
        self.start()

    def test_discovery_文件唔係呢個_issuer_就唔用(self):
        self.op.metadata['issuer'] = 'https://evil.example.test'
        with self.assertLogs('web.ignite', 'ERROR'):
            response = self.client.post('/auth/login')
        self.assertBackToLogin(response, 'unavailable')

    def test_next_淨係記自己網站嘅路徑_太長嘅唔記(self):
        self.start(next='/dashboard/')
        self.assertEqual(self.flow()[ignite.NEXT_KEY], '/dashboard/')
        for bad in ('https://evil.example.test/', '//evil.example.test/x', 'javascript:alert(1)',
                    '/' + 'a' * ignite.NEXT_MAX_LENGTH):
            with self.subTest(next=bad[:40]):
                self.start(next=bad)
                self.assertNotIn(ignite.NEXT_KEY, self.flow())

    def test_撳掣唔開_session_登入途中嘅資料放喺簽名_cookie(self):
        response = self.client.post('/auth/login', {'next': '/' + 'a' * (ignite.NEXT_MAX_LENGTH - 1)})
        self.assertNotIn(settings.SESSION_COOKIE_NAME, response.cookies)
        cookie = response.cookies[ignite.FLOW_COOKIE]
        self.assertEqual((cookie.key, cookie['path'], cookie['max-age'], cookie['samesite']),
                         ('signin_flow', '/auth/', 3600, 'Lax'))
        self.assertTrue(cookie['httponly'])
        self.assertFalse(cookie['secure'])
        # 兩條路由都喺 cookie 嘅 path 之下，browser 先會送返嚟
        for name in ('ignite-login', 'ignite-callback'):
            self.assertTrue(reverse(name).startswith(ignite.FLOW_PATH), name)
        # 連最長嘅 next 都遠低於 browser 嘅 4 KB 上限
        self.assertLess(len(cookie.value), 2500)
        flow = self.flow()
        states = [key for key in flow if key.startswith('_state_ignite_')]
        self.assertEqual(len(states), 1)
        self.assertEqual(set(flow) - set(states), {ignite.NEXT_KEY})
        # https 入嚟嘅話 cookie 帶 Secure
        self.assertTrue(self.client.post('/auth/login', secure=True).cookies[ignite.FLOW_COOKIE]['secure'])

    def test_再撳一次掣_之前嗰次就作廢(self):
        first = self.start()
        self.start()
        with self.assertLogs('web.ignite', 'WARNING') as logs:
            response = self.finish(first, self.id_token(first))
        self.assertBackToLogin(response, 'failed')
        self.assertEqual(logs.records[0].error, 'mismatching_state')
        self.assertNotIn('/oauth2/token', self.op.paths())

    @override_settings(SESSION_ENGINE='django.contrib.sessions.backends.db')
    def test_登入成功之前完全唔掂_DB(self):
        # session 用返 production 嗰個 DB engine：SimpleTestCase 一掂 DB 就爆，行得過即係冇掂
        params = self.start(next='/dashboard/')
        with self.assertLogs('web.ignite', 'WARNING'):
            response = self.finish(params, self.id_token(params, role='user'))
        self.assertEqual(response['Location'], '/accounts/login/?auth_error=forbidden')
        params = self.start()
        with self.assertLogs('web.ignite', 'WARNING'):
            response = self.client.get('/auth/callback', {'error': 'access_denied', 'state': params['state']})
        self.assertEqual(response['Location'], '/accounts/login/?auth_error=access_denied')
        with self.assertLogs('web.ignite', 'WARNING'):
            response = Client().get('/auth/callback', {'state': 'made-up', 'code': 'x'})
        self.assertEqual(response['Location'], '/accounts/login/?auth_error=failed')


class CallbackTests(IgniteTestCase):
    def test_成功登入_開_session_去返_next(self):
        params = self.start(next='/dashboard/')
        response = self.finish(params, self.id_token(params))
        self.assertEqual(response.status_code, 302)
        self.assertEqual(response['Location'], '/dashboard/')
        session = self.client.session
        self.assertEqual(session['_auth_user_id'], '42')
        self.assertEqual(session['_auth_user_backend'], 'web.ignite.IgniteBackend')
        # 登入途中嗰個 cookie 用完即棄
        self.assertEqual((response.cookies[ignite.FLOW_COOKIE].value,
                          response.cookies[ignite.FLOW_COOKIE]['max-age']), ('', 0))
        self.assertEqual(self.flow(), {})
        # 用 sub 認人；第一次登入：冇密碼，admin 係 staff + superuser
        self.get_or_create.assert_called_once_with(username=f'ignite-{SUB}')
        self.assertFalse(self.user.has_usable_password())
        self.assertTrue(self.user.is_staff and self.user.is_superuser)
        self.assertEqual(self.save.call_args_list[0].kwargs,
                         {'update_fields': ['password', 'is_staff', 'is_superuser']})

    def test_冇_next_就去首頁(self):
        params = self.start()
        response = self.finish(params, self.id_token(params))
        self.assertEqual(response['Location'], '/')

    def test_換_token_用_client_secret_basic_同_PKCE_verifier(self):
        params = self.start()
        self.finish(params, self.id_token(params))
        self.assertEqual(self.op.paths(),
                         ['/.well-known/openid-configuration', '/oauth2/token', '/oauth2/jwks'])
        call = self.op.calls[1]
        self.assertEqual(call.method, 'POST')
        expected = base64.b64encode(f'{CLIENT_ID}:{CLIENT_SECRET}'.encode()).decode()
        self.assertEqual(call.headers['Authorization'], f'Basic {expected}')
        body = dict(parse_qsl(call.body))
        self.assertEqual(body['grant_type'], 'authorization_code')
        self.assertEqual(body['code'], 'code-1')
        self.assertEqual(body['redirect_uri'], REDIRECT_URI)
        self.assertNotIn('client_secret', body)
        challenge = base64.urlsafe_b64encode(
            hashlib.sha256(body['code_verifier'].encode()).digest()).rstrip(b'=').decode()
        self.assertEqual(challenge, params['code_challenge'])
        for call in self.op.calls:
            self.assertEqual(call.timeout, ignite.HTTP_TIMEOUT)
            self.assertFalse(call.proxies)

    def test_同一個_state_用唔到第二次(self):
        params = self.start()
        token = self.id_token(params)
        self.finish(params, token)
        requests_before = len(self.op.calls)
        replay = Client()
        replay.cookies = self.client.cookies
        with self.assertLogs('web.ignite', 'WARNING') as logs:
            response = self.finish(params, token, client=replay)
        self.assertEqual(response['Location'], '/accounts/login/?auth_error=failed')
        self.assertEqual(logs.records[0].error, 'mismatching_state')
        self.assertEqual(len(self.op.calls), requests_before)

    def test_留低咗嘅舊_cookie_連_code_重播_Ignite_唔收第二次(self):
        params = self.start()
        saved = self.client.cookies[ignite.FLOW_COOKIE].value
        self.finish(params, self.id_token(params))
        # cookie 喺 browser 度，呢邊清唔到人哋留低嘅副本：重播會去到 token endpoint，
        # 靠 Ignite「一個 code 淨係用得一次」擋住
        replay = Client()
        replay.cookies[ignite.FLOW_COOKIE] = saved
        self.op.token = (400, {'error': 'invalid_grant'})
        with self.assertLogs('web.ignite', 'WARNING') as logs:
            response = self.finish(params, client=replay)
        self.assertBackToLogin(response, 'failed', client=replay)
        self.assertEqual(logs.records[0].error, 'invalid_grant')

    def test_cookie_俾人改過或者過咗時限_當冇開始過(self):
        params = self.start()
        value = self.client.cookies[ignite.FLOW_COOKIE].value
        self.client.cookies[ignite.FLOW_COOKIE] = value[:-2] + ('AA' if not value.endswith('AA') else 'BB')
        with self.assertLogs('web.ignite', 'WARNING') as logs:
            response = self.finish(params, self.id_token(params))
        self.assertBackToLogin(response, 'failed')
        self.assertEqual(logs.records[0].error, 'mismatching_state')
        params = self.start()
        with mock.patch.object(ignite, 'FLOW_MAX_AGE', -1), self.assertLogs('web.ignite', 'WARNING') as logs:
            response = self.finish(params, self.id_token(params))
        self.assertBackToLogin(response, 'failed')
        self.assertEqual(logs.records[0].error, 'mismatching_state')
        self.assertNotIn('/oauth2/token', self.op.paths())
        self.get_or_create.assert_not_called()

    def test_亂撞_callback_唔出外連_唔開_session(self):
        for query in ({}, {'state': 'made-up', 'code': 'x'}, {'code': 'x'}):
            with self.subTest(query=query):
                fresh = Client()
                with self.assertLogs('web.ignite', 'WARNING'):
                    response = fresh.get('/auth/callback', query)
                self.assertBackToLogin(response, 'failed', client=fresh)
                self.assertNotIn(settings.SESSION_COOKIE_NAME, response.cookies)
        self.assertEqual(self.op.calls, [])
        self.get_or_create.assert_not_called()

    def test_喺_Ignite_撳取消(self):
        params = self.start()
        with self.assertLogs('web.ignite', 'WARNING') as logs:
            response = self.client.get('/auth/callback', {
                'error': 'access_denied', 'error_description': 'cancelled', 'state': params['state']})
        self.assertBackToLogin(response, 'access_denied')
        self.assertEqual(logs.records[0].error, 'access_denied')
        self.assertEqual(response.cookies[ignite.FLOW_COOKIE]['max-age'], 0)
        self.assertEqual(self.op.paths(), ['/.well-known/openid-configuration'])

    def test_URL_帶嚟嘅錯誤字眼唔會出現喺頁面(self):
        with self.assertLogs('web.ignite', 'WARNING'):
            response = self.client.get('/auth/callback', {
                'error': '<script>alert(1)</script>', 'error_description': '<b>boo</b>'})
        self.assertBackToLogin(response, 'failed')
        page = self.client.get('/accounts/login/', {'auth_error': '<script>alert(1)</script>'})
        self.assertNotContains(page, 'alert(1)')
        self.assertNotContains(page, 'class="err"')

    def test_ID_token_驗唔過就唔畀入(self):
        now = int(time.time())
        # 每個個案：改咗嘅 claim → Authlib 報嘅錯誤代碼。log 嘅 detail 會講係邊個 claim。
        cases = {
            'nonce': ({'nonce': 'someone-elses-nonce'}, 'invalid_claim'),
            'nonce（冇）': ({'nonce': None}, 'missing_claim'),
            'aud': ({'aud': 'another-client'}, 'invalid_claim'),
            'iss': ({'iss': 'https://evil.example.test'}, 'invalid_claim'),
            'exp（過咗期）': ({'iat': now - 7200, 'exp': now - 3600}, 'expired_token'),
            'exp（冇）': ({'exp': None}, 'missing_claim'),
            'sub（冇）': ({'sub': None}, 'missing_claim'),
        }
        for name, (claims, error) in cases.items():
            with self.subTest(case=name):
                params = self.start()
                with self.assertLogs('web.ignite', 'WARNING') as logs:
                    response = self.finish(params, self.id_token(params, **claims))
                self.assertBackToLogin(response, 'failed')
                self.assertEqual(logs.records[0].error, error)
                if error != 'expired_token':
                    self.assertIn(name.split('（')[0], logs.records[0].detail)
        self.get_or_create.assert_not_called()

    def test_簽名唔係_Ignite_條_key_就唔畀入(self):
        params = self.start()
        with self.assertLogs('web.ignite', 'WARNING'):
            response = self.finish(params, self.id_token(params, key=_OTHER_KEY))
        self.assertBackToLogin(response, 'failed')
        # 用 client secret 當 HMAC key 簽（algorithm confusion）一樣唔收：淨係認 RS256
        params = self.start()
        forged = self.id_token(params, key=OctKey.import_key(CLIENT_SECRET), alg='HS256')
        with self.assertLogs('web.ignite', 'WARNING'):
            response = self.finish(params, forged)
        self.assertBackToLogin(response, 'failed')
        self.get_or_create.assert_not_called()

    def test_Ignite_換咗簽名_key_唔使重啟(self):
        params = self.start()
        self.finish(params, self.id_token(params))      # JWKS 攞咗一次，留喺 client
        rotated = RSAKey.generate_key(2048, parameters={'kid': 'rotated'})
        self.op.jwks = {'keys': [rotated.as_dict(private=False)]}
        params = self.start()
        response = self.finish(params, self.id_token(params, key=rotated, kid='rotated'))
        self.assertEqual(response['Location'], '/')
        self.assertEqual(self.op.paths().count('/oauth2/jwks'), 2)
        # 舊 key 簽嘅 token 之後唔再收
        other = Client()
        params = self.start(client=other)
        with self.assertLogs('web.ignite', 'WARNING'):
            response = self.finish(params, self.id_token(params), client=other)
        self.assertBackToLogin(response, 'failed', client=other)

    def test_token_回應冇_id_token_就唔畀入(self):
        params = self.start()
        self.op.token = (200, {'access_token': 'access-1', 'token_type': 'Bearer', 'expires_in': 600})
        with self.assertLogs('web.ignite', 'WARNING'):
            response = self.finish(params)
        self.assertBackToLogin(response, 'forbidden')
        self.get_or_create.assert_not_called()

    def test_token_endpoint_拒絕(self):
        params = self.start()
        self.op.token = (400, {'error': 'invalid_grant', 'error_description': 'code expired'})
        with self.assertLogs('web.ignite', 'WARNING') as logs:
            response = self.finish(params)
        self.assertBackToLogin(response, 'failed')
        self.assertEqual((logs.records[0].error, logs.records[0].detail), ('invalid_grant', 'code expired'))

    def test_token_endpoint_壞咗或者連唔到(self):
        params = self.start()
        self.op.token = (502, {'error': 'bad gateway'})
        with self.assertLogs('web.ignite', 'ERROR'):
            response = self.finish(params)
        self.assertBackToLogin(response, 'unavailable')
        params = self.start()
        self.op.error = requests.Timeout('read timed out')
        with self.assertLogs('web.ignite', 'ERROR'):
            response = self.finish(params)
        self.assertBackToLogin(response, 'unavailable')

    def test_角色唔夠就唔畀入_亦唔會開_user(self):
        for role in ('user', None, ['admin'], 'ADMIN'):
            with self.subTest(role=role):
                params = self.start()
                with self.assertLogs('web.ignite', 'WARNING') as logs:
                    response = self.finish(params, self.id_token(params, role=role))
                self.assertBackToLogin(response, 'forbidden')
                self.assertEqual(logs.records[0].getMessage(), 'Ignite 帳戶冇權限登入')
        self.get_or_create.assert_not_called()
        self.save.assert_not_called()

    def test_停用咗嘅_user_入唔到(self):
        self.user.is_active = False
        self.get_or_create.return_value = (self.user, False)
        params = self.start()
        with self.assertLogs('web.ignite', 'WARNING'):
            response = self.finish(params, self.id_token(params))
        self.assertBackToLogin(response, 'forbidden')


class LoginPageTests(IgniteTestCase):
    def test_登入頁得返一個去_Ignite_嘅掣_冇密碼欄(self):
        response = self.client.get('/accounts/login/', {'next': '/dashboard/'})
        self.assertContains(response, 'action="/auth/login"')
        self.assertContains(response, 'name="csrfmiddlewaretoken"')
        self.assertContains(response, '<input type="hidden" name="next" value="/dashboard/">', html=True)
        self.assertNotContains(response, 'name="password"')
        self.assertNotContains(response, 'name="username"')
        self.assertIn('no-store', response['Cache-Control'])
        self.assertEqual(self.op.calls, [])   # 開登入頁唔會連去 Ignite

    def test_三種語言(self):
        for lang, button, error in (
                ('hk', '用 Ignite 登入', '登入取消咗，或者呢個帳戶冇權限登入呢個網站。'),
                ('jp', 'Ignite でログイン',
                 'ログインがキャンセルされたか、このアカウントではこのサイトにログインできません。'),
                ('en', 'Sign in with Ignite',
                 'Sign-in was cancelled, or this account is not allowed to sign in to this site.')):
            with self.subTest(lang=lang):
                self.client.cookies['lang'] = lang
                response = self.client.get('/accounts/login/', {'auth_error': 'access_denied'})
                self.assertContains(response, button)
                self.assertContains(response, error)

    def test_每個失敗代碼都有對應嘅字_唔識嘅代碼就乜都唔顯示(self):
        for code in ('unavailable', 'access_denied', 'forbidden', 'failed'):
            with self.subTest(code=code):
                self.assertContains(self.client.get('/accounts/login/', {'auth_error': code}), 'class="err"')
        self.assertNotContains(self.client.get('/accounts/login/', {'auth_error': 'nope'}), 'class="err"')
        self.assertNotContains(self.client.get('/accounts/login/'), 'class="err"')

    def test_next_指去第二個網站就唔帶(self):
        response = self.client.get('/accounts/login/', {'next': 'https://evil.example.test/'})
        self.assertNotContains(response, 'evil.example.test')

    def test_用第二個網址開_指返去登記咗嗰個(self):
        ignite_settings = {**IGNITE_ON['IGNITE'], 'redirect_uri': 'https://flight.example.test/auth/callback'}
        with override_settings(IGNITE=ignite_settings):
            response = self.client.get('/accounts/login/')
        self.assertContains(response, 'href="https://flight.example.test/accounts/login/"')
        self.assertContains(response, 'flight.example.test')
        self.assertNotContains(response, 'action="/auth/login"')

    def test_改密碼同_admin_登入頁轉走(self):
        for path in ('/accounts/password_change/', '/accounts/password_change/done/'):
            with self.subTest(path=path):
                response = self.client.get(path)
                self.assertEqual((response.status_code, response['Location']), (302, f'{ISSUER}/account'))
        response = self.client.get('/admin/login/', {'next': '/admin/auth/user/'})
        self.assertEqual((response.status_code, response['Location']),
                         (302, '/accounts/login/?next=/admin/auth/user/'))
        response = self.client.get('/admin/login/')
        self.assertEqual(response['Location'], '/accounts/login/?next=/admin/')
        # 舊嘅密碼表格 POST 入嚟：冇嘢接
        self.assertEqual(self.client.post('/accounts/login/', {'username': 'a', 'password': 'b'}).status_code, 405)

    def test_本機密碼一律驗唔到(self):
        # SimpleTestCase 掂 DB 會爆：行得過即係連查都冇查
        self.assertIsNone(authenticate(RequestFactory().post('/accounts/login/'),
                                       username='admin', password='whatever'))
        self.assertNotIn('django.contrib.auth.backends.ModelBackend', settings.AUTHENTICATION_BACKENDS)


@override_settings(**PASSWORD_LOGIN)
class PasswordLoginModeTests(SimpleTestCase):
    """`ignite` 未填：同以前一樣用本機密碼，Ignite 嗰兩條路由當冇。"""

    def test_登入頁係密碼表格(self):
        response = self.client.get('/accounts/login/')
        self.assertContains(response, 'name="username"')
        self.assertContains(response, 'name="password"')
        self.assertNotContains(response, '/auth/login')

    def test_Ignite_路由_404(self):
        self.assertEqual(self.client.post('/auth/login').status_code, 404)
        self.assertEqual(self.client.get('/auth/callback', {'code': 'x', 'state': 'y'}).status_code, 404)

    def test_改密碼頁照舊要登入先入到(self):
        response = self.client.get('/accounts/password_change/')
        self.assertEqual((response.status_code, response['Location']),
                         (302, '/accounts/login/?next=/accounts/password_change/'))


@override_settings(**IGNITE_ON)
class IgniteBackendTests(SimpleTestCase):
    def setUp(self):
        self.user = User(pk=7, username=f'ignite-{SUB}')
        patcher = mock.patch.object(User._default_manager, 'get_or_create', return_value=(self.user, False))
        self.get_or_create = patcher.start()
        self.addCleanup(patcher.stop)
        patcher = mock.patch.object(User, 'save', autospec=True)
        self.save = patcher.start()
        self.addCleanup(patcher.stop)

    def _login(self, **claims):
        return ignite.IgniteBackend().authenticate(None, ignite_claims={'sub': SUB, 'role': 'admin', **claims})

    def test_舊_user_角色冇變就唔寫_DB(self):
        self.user.is_staff = self.user.is_superuser = True
        self.assertIs(self._login(), self.user)
        self.save.assert_not_called()

    def test_每次登入都跟返_Ignite_而家嘅角色(self):
        self.user.is_staff = self.user.is_superuser = True
        with override_settings(IGNITE={**IGNITE_ON['IGNITE'], 'allowed_roles': ('admin', 'user')}):
            self.assertIs(self._login(role='user'), self.user)
        self.assertFalse(self.user.is_staff or self.user.is_superuser)
        self.assertEqual(self.save.call_args.kwargs, {'update_fields': ['is_staff', 'is_superuser']})

    def test_sub_唔似樣就唔收(self):
        for sub in (None, '', 'has space', 'a/b', 'x' * 101, 42, ['a'], 'tab\tin', 'nl\n'):
            with self.subTest(sub=sub):
                self.assertIsNone(self._login(sub=sub))
        self.assertIsNone(ignite.IgniteBackend().authenticate(None))
        self.get_or_create.assert_not_called()

    def test_唔收用戶名同密碼(self):
        with self.assertRaises(TypeError):
            ignite.IgniteBackend().authenticate(None, username='admin', password='x')


class IgniteSettingsTests(SimpleTestCase):
    def test_四項填齊先開_issuer_尾斜線同空白會清走(self):
        parsed = project_settings._ignite_settings({
            'issuer': ' https://ignite.example.test/ ', 'client_id': ' abc ', 'client_secret': 's3\n',
            'redirect_uri': 'https://flight.example.test/auth/callback'})
        self.assertEqual(parsed, {
            'issuer': 'https://ignite.example.test', 'client_id': 'abc', 'client_secret': 's3',
            'redirect_uri': 'https://flight.example.test/auth/callback', 'allowed_roles': ('admin',)})

    def test_冇填就全部空_預設淨係_admin(self):
        for raw in (None, {}, {'issuer': None, 'allowed_roles': []}):
            with self.subTest(raw=raw):
                parsed = project_settings._ignite_settings(raw)
                self.assertEqual([parsed[key] for key in ignite.REQUIRED_SETTINGS], ['', '', '', ''])
                self.assertEqual(parsed['allowed_roles'], ('admin',))
        self.assertEqual(project_settings._ignite_settings({'allowed_roles': 'user'})['allowed_roles'], ('user',))
        self.assertEqual(project_settings._ignite_settings({'allowed_roles': ['admin', 'user']})['allowed_roles'],
                         ('admin', 'user'))

    def test_開咗_Ignite_就冇密碼_backend_未開就照舊(self):
        self.assertEqual(project_settings._auth_backends(True), ['web.ignite.IgniteBackend'])
        self.assertEqual(project_settings._auth_backends(False), [
            'web.login_throttle.LoginThrottleBackend', 'django.contrib.auth.backends.ModelBackend'])
        # 呢部機實際用緊嘅設定同上面一致
        self.assertEqual(settings.AUTHENTICATION_BACKENDS,
                         project_settings._auth_backends(settings.IGNITE_ENABLED))
        self.assertEqual(settings.IGNITE_ENABLED,
                         all(settings.IGNITE[key] for key in ignite.REQUIRED_SETTINGS))

    def test_sample_config_有_ignite_四項_而且係空(self):
        with open(settings.BASE_DIR / 'src' / 'config.example.json', encoding='utf-8') as f:
            sample = json.load(f)['ignite']
        self.assertEqual({key: sample[key] for key in ignite.REQUIRED_SETTINGS},
                         dict.fromkeys(ignite.REQUIRED_SETTINGS, ''))
        self.assertEqual(sample['allowed_roles'], ['admin'])

    def test_system_check(self):
        full = IGNITE_ON['IGNITE']
        with override_settings(IGNITE=project_settings._ignite_settings(None)):
            self.assertEqual(ignite.check_settings(None), [])
        with override_settings(IGNITE=full):
            self.assertEqual(ignite.check_settings(None), [])
        with override_settings(IGNITE={**full, 'client_secret': '', 'redirect_uri': ''}):
            (warning,) = ignite.check_settings(None)
        self.assertEqual(warning.id, 'web.W001')
        self.assertIn('client_secret, redirect_uri', warning.msg)
        self.assertNotIn(CLIENT_SECRET, warning.msg)
        for wrong in ('http://testserver/auth/callback/', 'http://testserver/callback',
                      'http://testserver/auth/callback?x=1'):
            with self.subTest(redirect_uri=wrong), override_settings(IGNITE={**full, 'redirect_uri': wrong}):
                (warning,) = ignite.check_settings(None)
                self.assertEqual(warning.id, 'web.W002')
