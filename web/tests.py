"""web 純函數 test —— 全部 `SimpleTestCase`，唔掂 DB。

點解一定要 SimpleTestCase：見 `tracking/tests.py` 個 module docstring。
"""

import json

from django.conf import settings
from django.http import HttpResponse
from django.test import RequestFactory, SimpleTestCase
from django.template.loader import get_template

from web.middleware import AircraftGooglebotBlockMiddleware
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
