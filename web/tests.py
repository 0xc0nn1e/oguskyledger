"""web 純函數 test —— 全部 `SimpleTestCase`，唔掂 DB。

點解一定要 SimpleTestCase：見 `tracking/tests.py` 個 module docstring。
"""

import json
from unittest import mock

from django.conf import settings
from django.core.exceptions import PermissionDenied
from django.http import HttpResponse
from django.template.loader import get_template
from django.test import RequestFactory, SimpleTestCase, override_settings

from planehistory import settings as project_settings
from web import login_throttle
from web.clientip import client_ip, client_net, is_direct_lan
from web.middleware import (
    AircraftGooglebotBlockMiddleware,
    ProxyHttpsRedirectMiddleware,
    SecureCookieMiddleware,
)
from web.views import _fmt_jst


class FmtJstTests(SimpleTestCase):
    """`web.views._fmt_jst()` —— push log 表格顯示用，容錯版時間格式化。"""

    def test_UTC_轉_JST_加_9_個鐘(self):
        self.assertEqual(_fmt_jst('2026-08-13T20:15:25+00:00'), '08-14 05:15:25')

    def test_已經係_JST_offset_唔會再加(self):
        self.assertEqual(_fmt_jst('2026-08-14T05:15:25+09:00'), '08-14 05:15:25')

    def test_冇值回長劃(self):
        self.assertEqual(_fmt_jst(None), '—')
        self.assertEqual(_fmt_jst(''), '—')

    def test_壞字串原樣回_唔會爆(self):
        # 呢個係 push log 頁嘅 render path，一筆爛資料唔應該炸親成頁。
        # 同 queries.fmt_ts 特登相反（嗰邊會 raise），差異喺兩邊 test 都釘死咗。
        self.assertEqual(_fmt_jst('唔係時間'), '唔係時間')
        self.assertEqual(_fmt_jst('2026-13-99'), '2026-13-99')

    def test_唔會靜靜哋當咗_UTC(self):
        # 用兩個代表同一刻但寫法唔同嘅 offset，結果一定要一樣，
        # 否則即係邊度漏咗 astimezone。
        self.assertEqual(
            _fmt_jst('2026-08-13T20:15:25+00:00'),
            _fmt_jst('2026-08-13T22:15:25+02:00'),
        )


class RobotsTxtTests(SimpleTestCase):
    """公開頁可以被索引，但唔畀 crawler 展開逐架飛機嘅重 request fan-out。"""

    def test_阻止_crawler_爬_aircraft_動態頁同_API(self):
        response = self.client.get('/robots.txt')

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response['Content-Type'], 'text/plain')
        self.assertEqual(
            response.content.decode(),
            'User-agent: *\n'
            'Disallow: /aircraft\n'
            'Disallow: /api/aircraft\n'
            'Disallow: /api/photo\n',
        )


class BaseTemplateTests(SimpleTestCase):
    def test_左上角時鐘顯示_JST(self):
        source = get_template('base.html').template.source

        self.assertIn('getUTCSeconds())} JST`', source)
        self.assertNotIn('getUTCSeconds())} JPT`', source)


class JapanAirportsDataTests(SimpleTestCase):
    """日本機場靜態圖層：資料完整，亦確保 template 真係交咗 URL 畀 map.js。"""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        path = settings.BASE_DIR / 'static' / 'data' / 'japan-airports.json'
        with path.open(encoding='utf-8') as f:
            cls.data = json.load(f)

    def test_只收日本陸上機場而且數量合理(self):
        airports = self.data['airports']

        self.assertGreaterEqual(len(airports), 250)
        self.assertEqual({a['type'] for a in airports}, {'large', 'medium', 'small'})
        self.assertTrue(all(20 <= a['lat'] <= 46 and 122 <= a['lon'] <= 154 for a in airports))

    def test_主要機場代碼同座標存在(self):
        airports = {a['code']: a for a in self.data['airports']}

        for code, iata in (('RJTT', 'HND'), ('RJAA', 'NRT'), ('RJBB', 'KIX'),
                           ('RJCC', 'CTS'), ('ROAH', 'OKA')):
            with self.subTest(code=code):
                self.assertEqual(airports[code]['iata'], iata)
                self.assertEqual(airports[code]['type'], 'large')

    def test_map_template_喺_script_之前提供機場資料_URL(self):
        source = get_template('web/map.html').template.source

        url_at = source.index('window.JAPAN_AIRPORTS_URL')
        map_js_at = source.index("{% static 'js/map.js' %}")
        self.assertLess(url_at, map_js_at)


class DatabaseSocketTimeoutTests(SimpleTestCase):
    """Web DB socket 一定要早過 gunicorn 30 秒 timeout 收手；management command 就要夠長。"""

    def test_web_用短_timeout_command_用長_timeout(self):
        from planehistory.settings import db_timeouts

        web = db_timeouts(web=True)
        self.assertLessEqual(web['connect_timeout'], 5)
        self.assertLessEqual(web['read_timeout'], 10)
        self.assertLessEqual(web['write_timeout'], 10)
        self.assertGreaterEqual(db_timeouts(web=False)['read_timeout'], 60)

    def test_wsgi_喺載入_settings_之前標記_web_process(self):
        import os
        import runpy
        from pathlib import Path
        from unittest import mock

        seen = {}

        def fake_get_wsgi_application():
            seen['flag'] = os.environ.get('PLANE_HISTORY_WEB')
            return object()

        with mock.patch.dict(os.environ), \
                mock.patch('django.core.wsgi.get_wsgi_application', fake_get_wsgi_application):
            os.environ.pop('PLANE_HISTORY_WEB', None)
            runpy.run_path(str(Path(settings.BASE_DIR) / 'planehistory' / 'wsgi.py'))
        self.assertEqual(seen['flag'], '1')


class AircraftUrlTests(SimpleTestCase):
    """飛機頁 URL 淨係收 ICAO hex（registry 有 `~` 開頭嘅非 ICAO 地址），亂嘢直接 404。"""

    def test_hex_先_match(self):
        from django.urls import Resolver404, resolve

        for ok in ('/aircraft/86ec12/', '/aircraft/86EC12/', '/aircraft/~2d0a5b/'):
            with self.subTest(path=ok):
                self.assertEqual(resolve(ok).url_name, 'aircraft-detail')
        for bad in ('/aircraft/86ec1/', '/aircraft/86ec123/', '/aircraft/xyz123/',
                    '/aircraft/<script>/', '/aircraft/~~86ec12/'):
            with self.subTest(path=bad), self.assertRaises(Resolver404):
                resolve(bad)


class AircraftGooglebotBlockMiddlewareTests(SimpleTestCase):
    def setUp(self):
        self.factory = RequestFactory()
        self.passed_downstream = False

    def _response(self, path, user_agent):
        def get_response(_request):
            self.passed_downstream = True
            return HttpResponse('ok')

        request = self.factory.get(path, HTTP_USER_AGENT=user_agent)
        return AircraftGooglebotBlockMiddleware(get_response)(request)

    def test_Googlebot_aircraft_path_即時回_403(self):
        for path in ('/aircraft/872fe4/', '/api/aircraft?icao=872fe4',
                     '/api/aircraft/track?icao=872fe4', '/api/photo?icao=872fe4'):
            with self.subTest(path=path):
                self.passed_downstream = False
                response = self._response(path, 'Mozilla/5.0 (compatible; Googlebot/2.1)')
                self.assertEqual(response.status_code, 403)
                self.assertEqual(response['X-Robots-Tag'], 'noindex, nofollow')
                self.assertFalse(self.passed_downstream)

    def test_普通訪客同_Googlebot_其他頁照常通過(self):
        cases = (
            ('/aircraft/872fe4/', 'Mozilla/5.0'),
            ('/stats/', 'Mozilla/5.0 (compatible; Googlebot/2.1)'),
            ('/robots.txt', 'Mozilla/5.0 (compatible; Googlebot/2.1)'),
        )
        for path, user_agent in cases:
            with self.subTest(path=path, user_agent=user_agent):
                self.passed_downstream = False
                response = self._response(path, user_agent)
                self.assertEqual(response.status_code, 200)
                self.assertTrue(self.passed_downstream)


_THROTTLE_CACHES = {
    'default': {'BACKEND': 'django.core.cache.backends.locmem.LocMemCache'},
    'login-throttle': {'BACKEND': 'django.core.cache.backends.locmem.LocMemCache',
                       'LOCATION': 'login-throttle-tests'},
}


class ClientIpTests(SimpleTestCase):
    """訪客 IP：淨係信 config 列明嘅代理轉交嘅 header。"""

    def setUp(self):
        self.factory = RequestFactory()

    def test_冇設定可信代理就用_REMOTE_ADDR_header_唔理(self):
        request = self.factory.get('/', REMOTE_ADDR='10.0.0.9', HTTP_CF_CONNECTING_IP='203.0.113.5')
        with override_settings(TRUSTED_PROXIES=frozenset(), CLIENT_IP_HEADER='HTTP_CF_CONNECTING_IP'):
            self.assertEqual(client_ip(request), '10.0.0.9')
            self.assertTrue(is_direct_lan(request))

    @override_settings(TRUSTED_PROXIES=frozenset({'10.0.0.2'}), CLIENT_IP_HEADER='HTTP_CF_CONNECTING_IP')
    def test_可信代理轉交嘅_header_先信(self):
        via_proxy = self.factory.get('/', REMOTE_ADDR='10.0.0.2', HTTP_CF_CONNECTING_IP='203.0.113.5')
        self.assertEqual(client_ip(via_proxy), '203.0.113.5')
        self.assertFalse(is_direct_lan(via_proxy))
        # LAN 上其他機直連、自己加 header 扮人：唔信
        spoof = self.factory.get('/', REMOTE_ADDR='10.0.0.9', HTTP_CF_CONNECTING_IP='203.0.113.5')
        self.assertEqual(client_ip(spoof), '10.0.0.9')
        self.assertTrue(is_direct_lan(spoof))
        # 代理冇帶 header，或者 header 唔係 IP：用返代理自己個 IP
        for bad in ({}, {'HTTP_CF_CONNECTING_IP': 'not-an-ip'}, {'HTTP_CF_CONNECTING_IP': ''}):
            with self.subTest(extra=bad):
                self.assertEqual(client_ip(self.factory.get('/', REMOTE_ADDR='10.0.0.2', **bad)), '10.0.0.2')

    @override_settings(TRUSTED_PROXIES=frozenset({'10.0.0.2'}), CLIENT_IP_HEADER='HTTP_X_FORWARDED_FOR')
    def test_X_Forwarded_For_用最尾嗰個(self):
        # 頭嗰個係訪客自己寫得嘅；最尾先係可信代理加嘅
        request = self.factory.get('/', REMOTE_ADDR='10.0.0.2', HTTP_X_FORWARDED_FOR='1.1.1.1, 203.0.113.5')
        self.assertEqual(client_ip(request), '203.0.113.5')

    @override_settings(TRUSTED_PROXIES=frozenset())
    def test_公網_IP_直連唔當_LAN(self):
        self.assertFalse(is_direct_lan(self.factory.get('/', REMOTE_ADDR='8.8.8.8')))
        self.assertTrue(is_direct_lan(self.factory.get('/', REMOTE_ADDR='172.16.5.20')))
        self.assertTrue(is_direct_lan(self.factory.get('/', REMOTE_ADDR='127.0.0.1')))
        self.assertFalse(is_direct_lan(self.factory.get('/', REMOTE_ADDR='')))


class ClientNetTests(SimpleTestCase):
    """限次數嘅單位：IPv4 逐個 IP，IPv6 成個 /64 當一個訪客。"""

    @override_settings(TRUSTED_PROXIES=frozenset({'10.0.0.2'}), CLIENT_IP_HEADER='HTTP_CF_CONNECTING_IP')
    def test_IPv6_收埋做_64_IPv4_照舊(self):
        def net(visitor):
            return client_net(RequestFactory().get('/', REMOTE_ADDR='10.0.0.2', HTTP_CF_CONNECTING_IP=visitor))
        self.assertEqual(net('8.8.8.8'), '8.8.8.8')
        self.assertEqual(net('2001:db8:1:2:aaaa:bbbb:cccc:dddd'), '2001:db8:1:2::/64')
        self.assertEqual(net('2001:db8:1:2::1'), net('2001:db8:1:2:ffff:ffff:ffff:ffff'))
        self.assertNotEqual(net('2001:db8:1:2::1'), net('2001:db8:1:3::1'))

    @override_settings(TRUSTED_PROXIES=frozenset())
    def test_壞咗嘅地址原樣交返(self):
        self.assertEqual(client_net(RequestFactory().get('/', REMOTE_ADDR='not-an-ip')), 'not-an-ip')


# 呢部機嘅 config.json 可能開咗 Ignite 登入（冇密碼 backend，睇 web/ignite.py）；
# 測本機密碼登入嘅 test 一律釘返做密碼模式，唔理部機填咗乜。
_PASSWORD_LOGIN = {'IGNITE_ENABLED': False,
                   'AUTHENTICATION_BACKENDS': project_settings._auth_backends(False)}


@override_settings(CACHES=_THROTTLE_CACHES, TRUSTED_PROXIES=frozenset({'10.0.0.2'}),
                   CLIENT_IP_HEADER='HTTP_CF_CONNECTING_IP', **_PASSWORD_LOGIN)
class LoginThrottleTests(SimpleTestCase):
    """登入錯太多次就暫時鎖（web/login_throttle.py）。全程唔掂 DB：鎖住嗰陣去唔到驗密碼。"""

    def setUp(self):
        self.factory = RequestFactory()
        login_throttle._cache().clear()
        self.addCleanup(login_throttle._cache().clear)

    def _internet(self, ip='203.0.113.5'):
        return self.factory.post('/accounts/login/', REMOTE_ADDR='10.0.0.2', HTTP_CF_CONNECTING_IP=ip)

    def _lan(self, ip='10.0.0.9'):
        return self.factory.post('/accounts/login/', REMOTE_ADDR=ip)

    def test_IPv6_換地址都係同一個訪客(self):
        t0 = 3_000_000.0
        with self.assertLogs('web.login_throttle', 'WARNING'):
            for i in range(login_throttle.IP_LIMIT):
                login_throttle.record_failure(self._internet(f'2001:db8:1:2::{i + 1:x}'), f'user{i}', now=t0 + i)
        self.assertGreater(login_throttle.locked_seconds(self._internet('2001:db8:1:2:ffff::9'), 'x', now=t0 + 60), 0)
        self.assertEqual(login_throttle.locked_seconds(self._internet('2001:db8:1:3::1'), 'x', now=t0 + 60), 0)

    def test_同一個_IP_錯夠次數就鎖_時間窗完就解(self):
        t0 = 1_000_000.0
        for i in range(login_throttle.IP_LIMIT - 1):
            login_throttle.record_failure(self._internet(), f'user{i}', now=t0 + i)
        self.assertEqual(login_throttle.locked_seconds(self._internet(), 'x', now=t0 + 60), 0)
        with self.assertLogs('web.login_throttle', 'WARNING') as logs:
            login_throttle.record_failure(self._internet(), 'last', now=t0 + 60)
        self.assertEqual(len(logs.records), 1)
        self.assertEqual(logs.records[0].ip, '203.0.113.5')
        # 由第一次錯開始計 15 分鐘
        self.assertEqual(login_throttle.locked_seconds(self._internet(), 'x', now=t0 + 61),
                         login_throttle.IP_WINDOW - 61)
        self.assertEqual(login_throttle.locked_seconds(self._internet('198.51.100.7'), 'x', now=t0 + 61), 0)
        self.assertEqual(login_throttle.locked_seconds(
            self._internet(), 'x', now=t0 + login_throttle.IP_WINDOW + 1), 0)

    def test_換_IP_撞同一個用戶名都會鎖_但屋企直連唔受影響(self):
        t0 = 2_000_000.0
        with self.assertLogs('web.login_throttle', 'WARNING'):
            for i in range(login_throttle.USER_LIMIT):
                login_throttle.record_failure(self._internet(f'198.51.100.{i}'), ' Alice ', now=t0 + i)
        fresh = self._internet('192.0.2.77')
        self.assertGreater(login_throttle.locked_seconds(fresh, 'alice', now=t0 + 100), 0)
        self.assertEqual(login_throttle.locked_seconds(fresh, 'someone-else', now=t0 + 100), 0)
        self.assertEqual(login_throttle.locked_seconds(self._lan(), 'alice', now=t0 + 100), 0)
        self.assertEqual(login_throttle.locked_seconds(
            fresh, 'alice', now=t0 + login_throttle.USER_WINDOW + 1), 0)

    def test_鎖住期間嘅嘗試唔計_成功登入會清數(self):
        request = self._lan()
        with self.assertLogs('web.login_throttle', 'WARNING'):
            for _ in range(login_throttle.IP_LIMIT):
                login_throttle.on_login_failed(None, {'username': 'alice'}, request=self._lan())
        self.assertGreater(login_throttle.locked_seconds(request, 'alice'), 0)
        with self.assertRaises(PermissionDenied):
            login_throttle.LoginThrottleBackend().authenticate(request, username='alice', password='x')
        self.assertGreater(request.login_throttle_wait, 0)
        before = login_throttle._cache().get('ip:10.0.0.9')
        login_throttle.on_login_failed(None, {'username': 'alice'}, request=request)   # 已鎖：唔計
        self.assertEqual(login_throttle._cache().get('ip:10.0.0.9'), before)

        class _User:
            def get_username(self):
                return 'alice'
        login_throttle.on_logged_in(None, self._lan(), _User())
        self.assertEqual(login_throttle.locked_seconds(self._lan(), 'alice'), 0)
        self.assertIsNone(login_throttle.LoginThrottleBackend().authenticate(
            self._lan(), username='alice', password='x'))

    def test_登入表格話畀人知要等幾耐(self):
        from django.utils import translation
        with self.assertLogs('web.login_throttle', 'WARNING'):
            for _ in range(login_throttle.IP_LIMIT):
                login_throttle.record_failure(self._lan(), 'alice')
        for form_class in (login_throttle.ThrottledAuthenticationForm,
                           login_throttle.ThrottledAdminAuthenticationForm):
            with self.subTest(form=form_class.__name__), translation.override('zh-hant'):
                form = form_class(self._lan(), data={'username': 'alice', 'password': 'whatever'})
                self.assertFalse(form.is_valid())   # 冇掂 DB：鎖住就去唔到 ModelBackend
                self.assertEqual(form.non_field_errors(), ['登入失敗次數太多，請 15 分鐘後再試。'])

    def test_unlock_login_指令即刻解鎖(self):
        from io import StringIO

        from django.core.management import call_command
        with self.assertLogs('web.login_throttle', 'WARNING'):
            for _ in range(login_throttle.IP_LIMIT):
                login_throttle.record_failure(self._lan(), 'alice')
        out = StringIO()
        call_command('unlock_login', stdout=out)
        self.assertEqual(json.loads(out.getvalue())['event'], 'login_unlocked')
        self.assertEqual(login_throttle.locked_seconds(self._lan(), 'alice'), 0)


@override_settings(**_PASSWORD_LOGIN)
class AuthSurfaceTests(SimpleTestCase):
    """登入相關嘅入口收窄：冇 password reset、API 唔收 Basic auth。"""

    def test_password_reset_四頁唔存在_登入同改密碼仲喺度(self):
        from django.urls import Resolver404, resolve
        for gone in ('/accounts/password_reset/', '/accounts/password_reset/done/',
                     '/accounts/reset/MQ/abc-def/', '/accounts/reset/done/'):
            with self.subTest(path=gone), self.assertRaises(Resolver404):
                resolve(gone)
        for path, name in (('/accounts/login/', 'login'), ('/accounts/logout/', 'logout'),
                           ('/accounts/password_change/', 'password_change'),
                           ('/accounts/password_change/done/', 'password_change_done')):
            with self.subTest(path=path):
                self.assertEqual(resolve(path).url_name, name)

    def test_API_淨係認_session_Basic_auth_唔會驗密碼(self):
        import base64
        self.assertEqual(settings.REST_FRAMEWORK['DEFAULT_AUTHENTICATION_CLASSES'],
                         ['rest_framework.authentication.SessionAuthentication'])
        self.assertEqual(settings.AUTHENTICATION_BACKENDS[0], 'web.login_throttle.LoginThrottleBackend')
        # 以前呢個 request 會攞 admin:guess 去查 DB 驗密碼（SimpleTestCase 之下會爆）；而家當冇登入
        token = base64.b64encode(b'admin:guess').decode()
        response = self.client.get('/api/me', HTTP_AUTHORIZATION=f'Basic {token}')
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), {'username': None})

    def test_admin_登入頁用有提示嘅表格(self):
        from django.contrib import admin

        import planehistory.urls  # noqa: F401  （設定 admin.site.login_form 嘅地方）
        self.assertIs(admin.site.login_form, login_throttle.ThrottledAdminAuthenticationForm)


class SecureCookieMiddlewareTests(SimpleTestCase):
    def _cookies(self, **extra):
        def get_response(_request):
            response = HttpResponse('ok')
            response.set_cookie('sessionid', 'abc', httponly=True)
            response.set_cookie('csrftoken', 'def')
            return response
        return SecureCookieMiddleware(get_response)(RequestFactory().get('/', **extra)).cookies

    @override_settings(SECURE_PROXY_SSL_HEADER=('HTTP_X_FORWARDED_PROTO', 'https'))
    def test_https_嘅_cookie_加_Secure_http_照舊(self):
        https = self._cookies(HTTP_X_FORWARDED_PROTO='https')
        self.assertTrue(https['sessionid']['secure'])
        self.assertTrue(https['csrftoken']['secure'])
        self.assertTrue(https['sessionid']['httponly'])
        for extra in ({}, {'HTTP_X_FORWARDED_PROTO': 'http'}):
            with self.subTest(extra=extra):
                http = self._cookies(**extra)
                self.assertFalse(http['sessionid']['secure'])
                self.assertFalse(http['csrftoken']['secure'])

    def test_排喺_session_同_csrf_前面(self):
        order = settings.MIDDLEWARE
        mine = order.index('web.middleware.SecureCookieMiddleware')
        self.assertLess(mine, order.index('django.contrib.sessions.middleware.SessionMiddleware'))
        self.assertLess(mine, order.index('django.middleware.csrf.CsrfViewMiddleware'))


_CF_HEADER = ('HTTP_CF_VISITOR', '{"scheme":"https"}')


class ProxyHttpsRedirectMiddlewareTests(SimpleTestCase):
    """經代理入嚟嘅 http 轉去 https；直連（冇代理 header）唔郁。"""

    def _response(self, path='/stats/?x=1', **extra):
        return ProxyHttpsRedirectMiddleware(lambda _r: HttpResponse('ok'))(RequestFactory().get(path, **extra))

    @override_settings(SECURE_PROXY_SSL_HEADER=_CF_HEADER, HTTPS_REDIRECT=True)
    def test_代理話訪客用_http_就_301(self):
        response = self._response(HTTP_CF_VISITOR='{"scheme":"http"}')
        self.assertEqual(response.status_code, 301)
        self.assertEqual(response['Location'], 'https://testserver/stats/?x=1')

    @override_settings(SECURE_PROXY_SSL_HEADER=_CF_HEADER, HTTPS_REDIRECT=True)
    def test_https_訪客同直連都照常(self):
        self.assertEqual(self._response(HTTP_CF_VISITOR='{"scheme":"https"}').status_code, 200)
        self.assertEqual(self._response().status_code, 200)                      # LAN / 本機直連
        self.assertEqual(self._response(HTTP_X_FORWARDED_PROTO='http').status_code, 200)   # 唔係設定嗰個 header

    @override_settings(SECURE_PROXY_SSL_HEADER=_CF_HEADER, HTTPS_REDIRECT=False)
    def test_預設關(self):
        self.assertEqual(self._response(HTTP_CF_VISITOR='{"scheme":"http"}').status_code, 200)

    def test_排喺最前_只後過_SecurityMiddleware(self):
        self.assertEqual(settings.MIDDLEWARE.index('web.middleware.ProxyHttpsRedirectMiddleware'), 1)

    @override_settings(SECURE_PROXY_SSL_HEADER=_CF_HEADER)
    def test_CF_Visitor_可以做_is_secure_嘅依據(self):
        factory = RequestFactory()
        self.assertTrue(factory.get('/', HTTP_CF_VISITOR='{"scheme":"https"}').is_secure())
        self.assertFalse(factory.get('/', HTTP_CF_VISITOR='{"scheme":"http"}').is_secure())
        # Cloudflare 去源站嗰段係 http 嗰陣，源站代理嘅 X-Forwarded-Proto 永遠係 http，唔可以靠佢
        self.assertFalse(factory.get('/', HTTP_X_FORWARDED_PROTO='https').is_secure())


class JsonLogTests(SimpleTestCase):
    """Django 嘅錯誤寫入 data/django-app.log，一行一個 JSON。"""

    def test_格式(self):
        import logging

        from planehistory.jsonlog import JsonLineFormatter
        request = RequestFactory().get('/api/today?day=secret-looking-value')
        try:
            raise ValueError('壞咗')
        except ValueError:
            import sys
            record = logging.LogRecord('django.request', logging.ERROR, __file__, 1,
                                       'Internal Server Error: %s', ('/api/today',), sys.exc_info())
        record.request = request
        record.status_code = 500
        record.ip = '203.0.113.5'
        record.not_serialisable = object()
        line = JsonLineFormatter().format(record)
        self.assertNotIn('\n', line)
        entry = json.loads(line)
        self.assertEqual(entry['level'], 'ERROR')
        self.assertEqual(entry['logger'], 'django.request')
        self.assertEqual(entry['message'], 'Internal Server Error: /api/today')
        self.assertEqual((entry['method'], entry['path'], entry['status']), ('GET', '/api/today', 500))
        self.assertEqual(entry['ip'], '203.0.113.5')
        self.assertNotIn('not_serialisable', entry)
        self.assertNotIn('secret-looking-value', line)      # query string 唔入 log
        self.assertIn('ValueError: 壞咗', entry['traceback'])
        self.assertTrue(entry['at'].endswith('+00:00'))

    def test_settings_有接駁(self):
        handler = settings.LOGGING['handlers']['app_file']
        self.assertTrue(handler['filename'].endswith('data/django-app.log'))
        self.assertEqual(settings.LOGGING['loggers']['django.request']['level'], 'ERROR')
        self.assertIn('web', settings.LOGGING['loggers'])


class PushRulesSystemAlertTests(SimpleTestCase):
    """/push-rules/ 「系統提示」：直升機群集同緊急 squawk 兩個開關。"""

    def test_每個開關都有_checkbox_同三語字(self):
        from web import views
        from web._legacy_strings import STRINGS
        from web.models import SiteConfig
        source = get_template('web/push_rules.html').template.source
        for name in views.SYSTEM_ALERT_FIELDS:
            self.assertIn(f'name="{name}"', source)
            SiteConfig._meta.get_field(name)    # 冇呢個欄會 raise
        keys = ('push_squawk_label', 'push_squawk_desc', 'push_first_type_label', 'push_first_airline_label',
                'push_first_airframe_label', 'push_first_desc')
        for lang in ('hk', 'jp', 'en'):
            for key in keys:
                self.assertTrue(STRINGS[lang][key], (lang, key))

    def test_新註冊號_push_預設關_其餘預設開(self):
        from web.models import SiteConfig
        defaults = {f.name: f.default for f in SiteConfig._meta.fields}
        self.assertIs(defaults['first_seen_airframe_enabled'], False)
        for name in ('squawk_alert_enabled', 'first_seen_type_enabled', 'first_seen_airline_enabled'):
            self.assertIs(defaults[name], True)

    def test_儲存會寫晒每個開關(self):
        from web import views
        cfg = mock.Mock(**{**dict.fromkeys(views.SYSTEM_ALERT_FIELDS, False), 'heli_cluster_enabled': True})
        request = RequestFactory().post('/push-rules/', {
            'action': 'system', 'squawk_alert_enabled': 'on', 'first_seen_airframe_enabled': 'on'})
        request.user = mock.Mock(is_authenticated=True)
        with mock.patch.object(views.SiteConfig, 'load', return_value=cfg):
            response = views.PushRulesView.as_view()(request)
        self.assertEqual(response.status_code, 302)
        self.assertIs(cfg.squawk_alert_enabled, True)
        self.assertIs(cfg.first_seen_airframe_enabled, True)
        self.assertIs(cfg.heli_cluster_enabled, False)   # 冇剔 = 關
        self.assertIs(cfg.first_seen_type_enabled, False)
        cfg.save.assert_called_once()


class HomeRareRankingTests(SimpleTestCase):
    """首頁「今日稀客」panel：template、JS 同三語字串要夾得埋。"""

    def test_template_有_panel_預設收埋(self):
        source = get_template('web/home.html').template.source
        self.assertIn('id="rare-section" hidden', source)
        for element_id in ('rare-title', 'rare-meta', 'rare-grid'):
            self.assertIn(f'id="{element_id}"', source)

    def test_JS_用到嘅字串同每個_badge_三語都有(self):
        import re

        from tracking.services import rare_ranking
        from web._legacy_strings import STRINGS
        script = (settings.BASE_DIR / 'static' / 'js' / 'home.js').read_text(encoding='utf-8')
        self.assertIn('/api/rare?day=', script)
        keys = set(re.findall(r'T\.(home_rare_\w+)', script)) | {'home_rare_tip'}
        keys |= {'rare_b_' + badge for badge in rare_ranking.BADGES}
        self.assertGreaterEqual(len(keys), 15)
        for lang in ('hk', 'jp', 'en'):
            for key in sorted(keys):
                self.assertTrue(STRINGS[lang].get(key), (lang, key))


class AircraftTrackReplayTests(SimpleTestCase):
    """單機頁嘅航跡來源標籤同重播：JS 用到嘅元素同三語字串要夾得埋。"""

    def test_JS_自己砌嘅元素同用到嘅字串都喺度(self):
        from web._legacy_strings import STRINGS
        script = (settings.BASE_DIR / 'static' / 'js' / 'aircraft.js').read_text(encoding='utf-8')
        for element_id in ('track-src', 'replay-bar', 'replay-btn', 'replay-pos', 'replay-info', 'profile-cursor'):
            self.assertIn(f'id="{element_id}"', script)
            self.assertIn(f"getElementById('{element_id}')", script)
        details = (settings.BASE_DIR / 'static' / 'js' / 'details.js').read_text(encoding='utf-8')
        self.assertIn('track_since_day', details)
        keys = ('ac_track_src_raw', 'ac_track_src_heatmap', 'ac_replay', 'details_note_passes_rx')
        for key in keys[:3]:
            self.assertIn(f'T.{key}', script)
        self.assertIn(f'T.{keys[3]}', details)
        for lang in ('hk', 'jp', 'en'):
            for key in keys:
                self.assertTrue(STRINGS[lang].get(key), (lang, key))


class StatsCoverageToggleTests(SimpleTestCase):
    """統計頁覆蓋圖嘅 30 日／全歷史切換：template、JS、CSS 同三語字串要夾得埋。"""

    def test_template_JS_CSS_字串(self):
        from web._legacy_strings import STRINGS
        source = get_template('web/stats.html').template.source
        self.assertIn('id="cov-toggle" hidden', source)                  # 未有全歷史資料就唔出
        for element_id, mode in (('cov-30d', '30d'), ('cov-all', 'all')):
            self.assertIn(f'id="{element_id}" data-mode="{mode}"', source)
        script = (settings.BASE_DIR / 'static' / 'js' / 'stats.js').read_text(encoding='utf-8')
        for needle in ('initCoverage(r)', 'r.coverage_all', "getElementById('cov-toggle')", 'T.stats_coverage_note_all'):
            self.assertIn(needle, script)
        css = (settings.BASE_DIR / 'static' / 'css' / 'stats.css').read_text(encoding='utf-8')
        for needle in ('.cov-toggle[hidden]', '.cov-btn[aria-pressed="true"]'):
            self.assertIn(needle, css)
        for lang in ('hk', 'jp', 'en'):
            for key in ('stats_coverage_30d', 'stats_coverage_all', 'stats_coverage_note', 'stats_coverage_note_all'):
                self.assertTrue(STRINGS[lang].get(key), (lang, key))
            self.assertIn('{days}', STRINGS[lang]['stats_coverage_note_all'])


class StatsForecastPanelTests(SimpleTestCase):
    """統計頁嘅接收健康度面板：template、JS、CSS 同三語字串要夾得埋。"""

    KEYS = ('hdr', 'line', 'outage', 'insufficient', 'gap', 'volume', 'since', 'updated', 'low24', 'missing', 'note')
    STATES = ('ok', 'watch', 'degraded', 'outage', 'insufficient', 'unknown')

    def test_template_JS_CSS_字串(self):
        from forecast import health
        from web._legacy_strings import STRINGS
        source = get_template('web/stats.html').template.source
        self.assertIn('id="panel-fc-health" hidden', source)             # 冇資料就唔出
        self.assertIn("js/stats-forecast.js", source)
        script = (settings.BASE_DIR / 'static' / 'js' / 'stats-forecast.js').read_text(encoding='utf-8')
        for needle in ("fetch('/api/forecast')", "getElementById('panel-fc-health')", 'h.missing',
                       "getElementById('fc-chart')"):
            self.assertIn(needle, script)
        self.assertNotIn('window.T', script)                             # 全域 T 要裸用
        css = (settings.BASE_DIR / 'static' / 'css' / 'stats.css').read_text(encoding='utf-8')
        for needle in ('.fc-ok .g', '.fc-watch .g', '.fc-degraded .g', '.fc-chart', '#fc-health-svg .ref'):
            self.assertIn(needle, css)
        for lang in ('hk', 'jp', 'en'):
            strings = STRINGS[lang]
            for key in [f'stats_fc_health_{k}' for k in self.KEYS] + ['stats_fc_ref_watch', 'stats_fc_ref_alert']:
                self.assertTrue(strings.get(key), (lang, key))
            for state in self.STATES:
                self.assertTrue(strings.get(f'stats_fc_state_{state}'), (lang, state))
                self.assertIn(f'{state}:', script)                       # 每個狀態都有符號
            for key, names in (('line', 'weo'), ('outage', 'wg'), ('insufficient', 'wem'), ('gap', 'g'),
                               ('volume', 'v'), ('since', 't'), ('updated', 't'), ('low24', 'pt')):
                for name in names:
                    self.assertIn('{' + name + '}', strings[f'stats_fc_health_{key}'], (lang, key))
            # 說明文字寫死咗規則嘅數字：規則改咗要跟住改
            for number in (health.REGULAR_SHARE[0], health.REF_DAYS, round(health.ENTER_BELOW * 100),
                           health.SUSTAIN // 60):
                self.assertIn(str(number), strings['stats_fc_health_note'], (lang, number))

    def test_飛過預告面板(self):
        from forecast import passes
        from web._legacy_strings import STRINGS
        source = get_template('web/stats.html').template.source
        self.assertIn('id="panel-fc-upcoming" hidden', source)           # 未登入 API 唔畀資料，一定係收埋
        self.assertIn("setTxt('hdr-fc-upcoming', 'stats_fc_up_hdr')", source)
        self.assertLess(source.index('id="panel-fc-health"'), source.index('id="panel-fc-upcoming"'))
        script = (settings.BASE_DIR / 'static' / 'js' / 'stats-forecast.js').read_text(encoding='utf-8')
        for needle in ("getElementById('panel-fc-upcoming')", 'data.passes', 'item.half_width_min', 'item.dark',
                       'item.feeder.dev_min', 'item.cross_season', 'doc.regulars_next', 'acc.by_callsign',
                       "item.status === 'overdue'", "item.status === 'seen'", 'aria-hidden="true"'):
            self.assertIn(needle, script)
        css = (settings.BASE_DIR / 'static' / 'css' / 'stats.css').read_text(encoding='utf-8')
        for needle in ('.fc-up .rtable td.s', '.fc-up > .rtable .t', '.fc-up .fc-ok .g', '.fc-up .fc-watch .g'):
            self.assertIn(needle, css)
        placeholders = {'next': 'hn', 'seen': 'td', 'late': 'n', 'early': 'n', 'p': 'p', 'adjusted': 'xd',
                        'none': 'ab', 'note': 'rab', 'acc': 'nscm', 'min': 'n'}
        plain = ('hdr', 'col_time', 'col_flight', 'col_status', 'upcoming', 'ontime', 'overdue', 'dark', 'cross',
                 'norules', 'by', 'by_n', 'by_mae', 'by_in', 'by_noshow')
        for lang in ('hk', 'jp', 'en'):
            strings = STRINGS[lang]
            self.assertEqual(len([key for key in strings if key.startswith('stats_fc_up_')]),
                             len(plain) + len(placeholders), lang)
            for key in (*plain, *placeholders):
                self.assertTrue(strings.get(f'stats_fc_up_{key}'), (lang, key))
                self.assertIn(f'stats_fc_up_{key}', script + source, key)
            for key, names in placeholders.items():
                for name in names:
                    self.assertIn('{' + name + '}', strings[f'stats_fc_up_{key}'], (lang, key))
            # 說明文字寫死咗規則嘅數字：規則改咗要跟住改
            self.assertIn(str(passes.LOOKBACK_DAYS), strings['stats_fc_up_note'], lang)
            self.assertIn(str(passes.ACCURACY_DAYS), strings['stats_fc_up_acc'], lang)
            self.assertIn(str(passes.ACCURACY_DAYS), strings['stats_fc_up_by'], lang)
            self.assertIn(str(passes.PRESENCE_DAYS), strings['stats_fc_up_p'], lang)

    def test_估目的地面板(self):
        from forecast import dest
        from web._legacy_strings import STRINGS
        source = get_template('web/stats.html').template.source
        self.assertIn('id="panel-fc-dest" hidden', source)              # 未公開、未登入、冇資料：都係收埋
        self.assertIn("setTxt('hdr-fc-dest', 'stats_fc_dest_hdr')", source)
        self.assertLess(source.index('id="hdr-routes"'), source.index('id="panel-fc-dest"'))
        script = (settings.BASE_DIR / 'static' / 'js' / 'stats-forecast.js').read_text(encoding='utf-8')
        for needle in ("getElementById('panel-fc-dest')", 'data.dest', 'doc.by_region', 'doc.route_check',
                       'doc.track_check.regions', 'doc.published', 'doc.window_days', 'T[`fc_region_${r.key}`]'):
            self.assertIn(needle, script)
        css = (settings.BASE_DIR / 'static' / 'css' / 'stats.css').read_text(encoding='utf-8')
        self.assertIn('.fc-dest > .rtable', css)
        # 單機頁：估計用另一個欄位，「≈」標明，有估計先出註腳
        page = (settings.BASE_DIR / 'static' / 'js' / 'aircraft.js').read_text(encoding='utf-8')
        for needle in ('p.to_airport ? esc(p.to_airport) : (p.dest_est ? destEst(p.dest_est)', '≈ ${esc(',
                       'T[`fc_region_${e.region}`]', 'id="pass-est-note" hidden', 'T.ac_dest_est_note',
                       'T.ac_dest_est_route', 'T.ac_dest_est_track'):
            self.assertIn(needle, page)
        self.assertIn('.ptable .dest-est', (settings.BASE_DIR / 'static' / 'css' / 'aircraft.css').read_text())
        placeholders = {'line': 'dnm', 'perday': 'n', 'none': 'd', 'note_route': 'nap', 'note_route_off': 'na',
                        'note_track': 'nhp', 'note_late': 'nh'}
        plain = ('hdr', 'share', 'col_region', 'col_total', 'col_route', 'col_track', 'note_est',
                 'note_track_off', 'note_late_none', 'note_shadow')
        for lang in ('hk', 'jp', 'en'):
            strings = STRINGS[lang]
            self.assertEqual(len([key for key in strings if key.startswith('stats_fc_dest_')]),
                             len(plain) + len(placeholders), lang)
            for key in (*plain, *placeholders):
                self.assertTrue(strings.get(f'stats_fc_dest_{key}'), (lang, key))
                self.assertIn(f'stats_fc_dest_{key}', script + source, key)
            for key, names in placeholders.items():
                for name in names:
                    self.assertIn('{' + name + '}', strings[f'stats_fc_dest_{key}'], (lang, key))
            # job 會出嘅每個區域 key 都要有顯示名
            self.assertEqual({key[len('fc_region_'):] for key in strings if key.startswith('fc_region_')},
                             set(dest.REGIONS), lang)
            for key in ('ac_dest_est_route', 'ac_dest_est_track', 'ac_dest_est_note'):
                self.assertTrue(strings.get(key), (lang, key))
            self.assertIn('≈', strings['ac_dest_est_note'], lang)
            self.assertIn('≈', strings['stats_fc_dest_note_est'], lang)
            # 說明文字寫死咗規則嘅數字：規則改咗要跟住改
            for number in (dest.MIN_CHECK_N, f'{dest.MIN_ROUTE_SHARE:.0%}'):
                self.assertIn(str(number), strings['stats_fc_dest_note_route_off'], (lang, number))

    def test_流量預測面板(self):
        from forecast import traffic
        from web._legacy_strings import STRINGS
        source = get_template('web/stats.html').template.source
        self.assertIn('id="panel-fc-traffic" hidden', source)
        for needle in ('id="fc-traffic-today" data-day="today"', 'id="fc-traffic-tomorrow" data-day="tomorrow"',
                       "setTxt('hdr-fc-traffic', 'stats_fc_traffic_hdr')"):
            self.assertIn(needle, source)
        script = (settings.BASE_DIR / 'static' / 'js' / 'stats-forecast.js').read_text(encoding='utf-8')
        for needle in ("getElementById('panel-fc-traffic')", 'data.traffic', "'#fc-traffic-toggle .cov-btn'",
                       'doc.now_hour', 'h.dark'):
            self.assertIn(needle, script)
        css = (settings.BASE_DIR / 'static' / 'css' / 'stats.css').read_text(encoding='utf-8')
        for needle in ('#fc-traffic-svg .bar', '#fc-traffic-svg .fline', '#fc-traffic-svg .band', '.fc-legend .sw.fline'):
            self.assertIn(needle, css)
        placeholders = {'sofar': 'hafd', 'total': 'n', 'peak': 'hn', 'refs': 'd', 'acc': 'nmwc'}
        plain = ('hdr', 'today', 'tomorrow', 'actual', 'forecast', 'band', 'partial', 'dark', 'none', 'holiday', 'note')
        for lang in ('hk', 'jp', 'en'):
            strings = STRINGS[lang]
            for key in (*plain, *placeholders):
                self.assertTrue(strings.get(f'stats_fc_traffic_{key}'), (lang, key))
                self.assertIn(f'stats_fc_traffic_{key}', script + source, key)
            for key, names in placeholders.items():
                for name in names:
                    self.assertIn('{' + name + '}', strings[f'stats_fc_traffic_{key}'], (lang, key))
            # 說明文字寫死咗規則嘅數字：規則改咗要跟住改
            for number in (traffic.REFS, traffic.BAND_WIDEN_PCT):
                self.assertIn(str(number), strings['stats_fc_traffic_note'], (lang, number))

    def test_高空風面板(self):
        from forecast import winds
        from web._legacy_strings import STRINGS
        source = get_template('web/stats.html').template.source
        self.assertIn('id="panel-fc-winds" hidden', source)
        self.assertIn("setTxt('hdr-fc-winds', 'stats_fc_winds_hdr')", source)
        script = (settings.BASE_DIR / 'static' / 'js' / 'stats-forecast.js').read_text(encoding='utf-8')
        for needle in ("getElementById('panel-fc-winds')", 'data.winds', 'doc.band_ft', 'doc.jet_floor_ft',
                       'b.dir_deg + 180', 'T.stats_compass_dir', '{ ArrowDown: -1, ArrowUp: 1 }'):
            self.assertIn(needle, script)
        css = (settings.BASE_DIR / 'static' / 'css' / 'stats.css').read_text(encoding='utf-8')
        for needle in ('.fc-winds-cols', '#fc-winds-svg .bar.jet', '#fc-winds-svg .arrow', '.fc-svg .cross-dot'):
            self.assertIn(needle, css)
        placeholders = {'jet_line': ('lo', 'hi', 'd', 'deg'), 'jet_none': ('f',), 'window': ('h', 'n', 'a'),
                        'stale': ('t',), 'summary': ('n', 'a', 'b'), 'band': ('lo', 'hi'), 'wind': ('s', 'd', 'deg'),
                        'iqr': ('a', 'b'), 'temp': ('t',), 'n': ('n', 'a'), 'daily_hdr': ('n',),
                        'daily_pt': ('d', 's', 'a'), 'daily_none': ('d',), 'daily_summary': ('n', 's', 'd')}
        plain = ('hdr', 'jet', 'key', 'nodata', 'note')
        for lang in ('hk', 'jp', 'en'):
            strings = STRINGS[lang]
            self.assertEqual(len(strings['stats_compass_dir']), 8, lang)     # 風向名用返羅盤嗰八個方位
            for key in (*plain, *placeholders):
                self.assertTrue(strings.get(f'stats_fc_winds_{key}'), (lang, key))
                self.assertIn(f'stats_fc_winds_{key}', script + source, key)
            for key, names in placeholders.items():
                for name in names:
                    self.assertIn('{' + name + '}', strings[f'stats_fc_winds_{key}'], (lang, key))
            # 說明文字寫死咗規則嘅數字：規則改咗要跟住改
            for number in (f'{winds.BAND_FT:,}', winds.MIN_OBS, winds.MIN_AIRCRAFT):
                self.assertIn(str(number), strings['stats_fc_winds_note'], (lang, number))


class YearReviewPageTests(SimpleTestCase):
    """年度回顧頁：URL、預設年份、template／JS／三語字串要夾得埋。"""

    def _view(self, path, years, days=None, **kwargs):
        from web import views

        def load(year):
            if days is None or year not in days:
                raise views.year_review.SnapshotUnavailable('未生成')
            return {'period': {'days': days[year]}}

        request = RequestFactory().get(path)
        request.user = mock.Mock(is_authenticated=False)
        with mock.patch.object(views.year_review, 'available_years', return_value=years), \
                mock.patch.object(views.year_review, 'load_snapshot', side_effect=load), \
                mock.patch.object(views.TemplateView, 'get', return_value=HttpResponse('page')) as render:
            response = views.YearReviewView.as_view()(request, **kwargs)
        return response, render

    def test_URL(self):
        from django.urls import Resolver404, resolve
        self.assertEqual(resolve('/year/').url_name, 'year-index')
        match = resolve('/year/2026/')
        self.assertEqual((match.url_name, match.kwargs), ('year-review', {'year': 2026}))
        for bad in ('/year/abc/', '/year/2026/x/'):
            with self.subTest(path=bad), self.assertRaises(Resolver404):
                resolve(bad)

    def test_冇講邊年就跳去最新一個夠資料嘅年(self):
        response, render = self._view('/year/', [2026, 2027], {2026: 257, 2027: 3})
        self.assertEqual((response.status_code, response['Location']), (302, '/year/2026/'))
        render.assert_not_called()
        response, _ = self._view('/year/', [2026, 2027], {2026: 257, 2027: 40})
        self.assertEqual(response['Location'], '/year/2027/')
        # 讀唔到（例如舊版本嘅檔）嘅年份唔會揀做預設
        response, _ = self._view('/year/', [2026, 2027], {2026: 257})
        self.assertEqual(response['Location'], '/year/2026/')

    def test_未計嘅年份_404_一年都未計好照出頁(self):
        from django.http import Http404
        with self.assertRaises(Http404):
            self._view('/year/2025/', [2026], {2026: 257}, year=2025)
        response, render = self._view('/year/', [])
        self.assertEqual(response.status_code, 200)
        self.assertEqual(render.call_args.kwargs, {'year': None, 'years': []})
        response, render = self._view('/year/2026/', [2026], {2026: 257}, year=2026)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(render.call_args.kwargs, {'year': 2026, 'years': [2026]})

    def test_context_帶年份同可揀嘅年份(self):
        from web import views
        request = RequestFactory().get('/year/2026/')
        request.COOKIES['lang'] = 'en'
        view = views.YearReviewView()
        view.setup(request, year=2026)
        with mock.patch.object(views.SiteConfig, 'load', return_value=mock.Mock(page_size=50)):
            ctx = view.get_context_data(year=2026, years=[2026, 2027])
        self.assertEqual((ctx['year'], ctx['years_json'], ctx['lang_code']), (2026, '[2026, 2027]', 'en'))
        self.assertEqual(ctx['T']['year_heading'], '{y} IN REVIEW')

    def test_template_有_JS_要用嘅每個元素(self):
        import re
        source = get_template('web/year.html').template.source
        script = (settings.BASE_DIR / 'static' / 'js' / 'year.js').read_text(encoding='utf-8')
        self.assertIn('fetch(`/api/year/${YEAR}`)', script)
        self.assertIn("{% static 'js/year.js' %}", source)
        self.assertIn("{% static 'css/year.css' %}", source)
        ids = set(re.findall(r"\$\('([\w-]+)'\)", script))
        ids |= set(re.findall(r"(?:bars|table|renderTop|renderAircraftList)\('([\w-]+)'", script))
        self.assertGreaterEqual(len(ids), 25)
        for element_id in sorted(ids):
            self.assertIn(f'id="{element_id}"', source, element_id)
        self.assertIn('id="year-body" hidden', source)
        self.assertIn('id="year-range-panel" hidden', source)      # 有位置資料先顯示

    def test_用到嘅字串三語都有_佔位符一致(self):
        import re

        from web._legacy_strings import STRINGS
        source = get_template('web/year.html').template.source
        script = (settings.BASE_DIR / 'static' / 'js' / 'year.js').read_text(encoding='utf-8')
        keys = set(re.findall(r'\bT\.(\w+)', script)) | set(re.findall(r"tpl\('(\w+)'", script))
        keys |= set(re.findall(r"setTxt\('[\w-]+', '(\w+)'\)", source)) | {'year_title', 'nav_year'}
        self.assertGreaterEqual(len([k for k in keys if k.startswith('year_')]), 50)
        for key in sorted(keys):
            shapes = set()
            for lang in ('hk', 'jp', 'en'):
                value = STRINGS[lang].get(key)
                self.assertTrue(value, (lang, key))
                shapes.add(tuple(sorted(re.findall(r'\{(\w+)\}', value))) if isinstance(value, str) else len(value))
            self.assertEqual(len(shapes), 1, key)
        # 冇用到嘅 year_ 字串唔好留
        unused = {k for k in STRINGS['hk'] if k.startswith('year_')} - keys
        self.assertEqual(unused, set())

    def test_nav_有年度回顧(self):
        source = get_template('base.html').template.source
        self.assertIn('<a href="/year/">${esc(T.nav_year || \'YEAR\')}</a>', source)
