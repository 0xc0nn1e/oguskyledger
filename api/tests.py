"""api 純函數 test —— 全部 `SimpleTestCase`，唔掂 DB。

點解一定要 SimpleTestCase：見 `tracking/tests.py` 個 module docstring。
"""

from unittest import mock

from django.core.cache import cache
from django.test import RequestFactory, SimpleTestCase, override_settings
from rest_framework.test import force_authenticate

from api import views
from tracking.services import queries


class DayParamTests(SimpleTestCase):
    """`?day=` 唔係真日子就回 400：以前會喺 jst_day_utc_bounds() raise，變 500。"""

    def test_壞日子回_400_唔會掂_DB(self):
        factory = RequestFactory()
        for view, path in ((views.today, '/api/today'), (views.summary, '/api/summary'),
                           (views.rare, '/api/rare')):
            # 0001-01-01 係真日子，但 JST 00:00 轉做 UTC 會跌出 datetime 範圍（以前係 500）
            for bad in ('abc', '2026-13-01', '2026-02-30', '20261212', '2026-W50-6', '2026-12-1',
                        '2026-12-12\n', '２０２６-１２-１２', "2026-12-12' OR 1=1 --", '0001-01-01'):
                with self.subTest(path=path, day=bad):
                    response = view(factory.get(path, {'day': bad}))
                    self.assertEqual(response.status_code, 400)
                    self.assertEqual(response.data, {'error': 'bad_day'})

    def test_真日子照用_冇就用今日(self):
        factory = RequestFactory()
        self.assertEqual(views._day_param(factory.get('/api/today', {'day': '2028-02-29'})),
                         '2028-02-29')
        self.assertEqual(views._day_param(factory.get('/api/today', {'day': '9999-12-31'})),
                         '9999-12-31')
        today = views._day_param(factory.get('/api/today'))
        self.assertRegex(today, r'^\d{4}-\d{2}-\d{2}$')


class TodayQueryCountTests(SimpleTestCase):
    """`/api/today`：冇 filter 嗰陣 dropdown 選項同表格係同一批 row，唔好 query 兩次。"""

    ROW = {'country': '日本', 'operator': 'Peach', 'aircraft_type': 'A320', 'from_airport': '-',
           'to_airport': '-', 'category': 'A3'}

    def _calls(self, params):
        with mock.patch.object(queries, 'query_rows', return_value=[dict(self.ROW)]) as query_rows, \
                mock.patch.object(queries, 'raw_retention_floor_day', return_value=None), \
                mock.patch.object(views, '_page_size', return_value=50):
            response = views.today(RequestFactory().get('/api/today', {'day': '2026-12-12', **params}))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data['operators'], ['Peach'])
        return query_rows.call_count

    def test_冇_filter_只_query_一次_有_filter_先兩次(self):
        self.assertEqual(self._calls({}), 1)
        self.assertEqual(self._calls({'page': '1', 'sort': 'samples'}), 1)
        self.assertEqual(self._calls({'operator': 'Peach'}), 2)


_OWNER = mock.Mock(is_authenticated=True)


class TrackRangeTests(SimpleTestCase):
    """`/api/aircraft/track`：時間範圍要合理，唔可以一次過攞晒一架機嘅座標。"""

    def setUp(self):
        cache.clear()
        self.addCleanup(cache.clear)

    def _get(self, params):
        with mock.patch.object(queries, 'query_aircraft_track', return_value=[{'ts': 'x'}]) as query:
            response = views.aircraft_track(RequestFactory().get('/api/aircraft/track', params))
        return response, query

    def test_一個_pass_嘅範圍照常_界線統一做_UTC_6_位微秒(self):
        response, query = self._get({'icao': '86ec12', 'from': '2026-12-24T03:58:05.106308+00:00',
                                     'to': '2026-12-24T04:10:00+00:00'})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data, {'points': [{'ts': 'x'}]})
        query.assert_called_once_with('86ec12', '2026-12-24T03:58:05.106308+00:00',
                                      '2026-12-24T04:10:00.000000+00:00')
        # 其他時區寫法都轉返做 UTC，同 seen_at 字串比較先啱
        _, query = self._get({'icao': '86ec12', 'from': '2026-12-24T12:58:05+09:00',
                              'to': '2026-12-24T13:10:00+09:00'})
        query.assert_called_once_with('86ec12', '2026-12-24T03:58:05.000000+00:00',
                                      '2026-12-24T04:10:00.000000+00:00')

    def test_範圍唔合格回_400_唔會查_DB(self):
        ok_from, ok_to = '2026-12-24T03:00:00+00:00', '2026-12-24T04:00:00+00:00'
        for params in (
                {'icao': '86ec12'},                                              # 冇範圍
                {'icao': '86ec12', 'from': ok_from},                             # 得一邊
                {'icao': '86ec12', 'from': ok_to, 'to': ok_from},                # 掉轉
                {'icao': '86ec12', 'from': '2026-11-24T00:00:00+00:00', 'to': ok_to},   # 成個月
                {'icao': '86ec12', 'from': ok_from, 'to': '2026-12-24T15:00:01+00:00'},  # 啱啱過 12 個鐘
                {'icao': '86ec12', 'from': '2026-12-24T03:00:00', 'to': '2026-12-24T04:00:00'},  # 冇時區
                {'icao': '86ec12', 'from': 'abc', 'to': "' OR 1=1 --"},
        ):
            with self.subTest(params=params):
                response, query = self._get(params)
                self.assertEqual(response.status_code, 400)
                self.assertEqual(response.data, {'error': 'bad_range'})
                query.assert_not_called()


@override_settings(TRUSTED_PROXIES=frozenset({'10.0.0.2'}), CLIENT_IP_HEADER='HTTP_CF_CONNECTING_IP')
class TrackThrottleTests(SimpleTestCase):
    """未登入嘅軌跡查詢按訪客 IP 限速；登入咗唔限。"""

    PARAMS = {'icao': '86ec12', 'from': '2026-12-24T03:00:00+00:00', 'to': '2026-12-24T04:00:00+00:00'}
    RATES = {'track_burst': '3/min', 'track_daily': '5/day'}

    def setUp(self):
        cache.clear()
        self.addCleanup(cache.clear)
        for cls in (views.TrackBurstThrottle, views.TrackDailyThrottle):
            patcher = mock.patch.object(cls, 'THROTTLE_RATES', self.RATES)
            patcher.start()
            self.addCleanup(patcher.stop)
        patcher = mock.patch.object(queries, 'query_aircraft_track', return_value=[])
        patcher.start()
        self.addCleanup(patcher.stop)

    def _status(self, visitor, user=None):
        request = RequestFactory().get('/api/aircraft/track', self.PARAMS,
                                       REMOTE_ADDR='10.0.0.2', HTTP_CF_CONNECTING_IP=visitor)
        if user is not None:
            force_authenticate(request, user=user)
        return views.aircraft_track(request).status_code

    def test_同一個訪客過咗上限回_429_其他訪客唔受影響(self):
        self.assertEqual([self._status('8.8.8.8') for _ in range(4)], [200, 200, 200, 429])
        # 經同一部反向代理入嚟嘅另一個訪客：自己計自己
        self.assertEqual(self._status('8.8.4.4'), 200)

    def test_每日上限(self):
        with mock.patch.object(views.TrackBurstThrottle, 'THROTTLE_RATES',
                               {'track_burst': '100/min', 'track_daily': '5/day'}):
            self.assertEqual([self._status('8.8.8.8') for _ in range(6)], [200] * 5 + [429])

    def test_登入咗唔限(self):
        self.assertEqual([self._status('8.8.8.8', user=_OWNER) for _ in range(8)], [200] * 8)

    def test_settings_有設速率(self):
        from django.conf import settings
        rates = settings.REST_FRAMEWORK['DEFAULT_THROTTLE_RATES']
        self.assertEqual(set(rates), {'track_burst', 'track_daily'})


class StatsCoverageTests(SimpleTestCase):
    """`/api/stats`：未登入只攞到公開版覆蓋圖（圓心化整），登入咗先係真座標版。"""

    def _data(self, user=None):
        payload = {'hourly': [1, 2], 'coverage': {'approx': True, 'max': 300.0}}
        request = RequestFactory().get('/api/stats')
        if user is not None:
            force_authenticate(request, user=user)
        with mock.patch.object(views, 'get_stats_section', return_value=(payload, '2026-12-24T00:00:00+00:00')), \
                mock.patch.object(views, 'get_exact_coverage', return_value={'approx': False, 'max': 301.4}):
            response = views.stats(request)
        self.assertEqual(response.status_code, 200)
        # cache 入面嗰份係幾個 request 共用嘅，唔可以俾登入版改咗
        self.assertEqual(payload['coverage'], {'approx': True, 'max': 300.0})
        return response

    def test_未登入係公開版_登入先係真座標版(self):
        public = self._data()
        self.assertEqual(public.data['coverage'], {'approx': True, 'max': 300.0})
        self.assertNotIn('Cache-Control', public)
        owner = self._data(user=_OWNER)
        self.assertEqual(owner.data['coverage'], {'approx': False, 'max': 301.4})
        self.assertEqual(owner.data['hourly'], [1, 2])
        self.assertEqual(owner['Cache-Control'], 'private, no-store')


class RareApiTests(SimpleTestCase):
    """`/api/rare`：只讀預先計好嘅稀客排行快照。"""

    def _get(self, **patch):
        with mock.patch.object(views.rare_ranking, 'get_day', **patch) as get_day:
            response = views.rare(RequestFactory().get('/api/rare', {'day': '2026-12-22'}))
        return response, get_day

    def test_正常回當日嘅榜同生成時間(self):
        payload = {'day': '2026-12-22', 'generated_at': '2026-12-24T05:00:00+00:00', 'pending': False,
                   'items': [{'icao': '500416', 'rank': 1}]}
        response, get_day = self._get(return_value=payload)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data, payload)
        self.assertEqual(response['X-Rare-Ranking-Generated-At'], '2026-12-24T05:00:00+00:00')
        get_day.assert_called_once_with('2026-12-22')

    def test_快照未準備好回_503_日子超出範圍回_404(self):
        response, _ = self._get(side_effect=views.rare_ranking.SnapshotUnavailable('未生成'))
        self.assertEqual((response.status_code, response.data), (503, {'error': 'rare_ranking_unavailable'}))
        response, _ = self._get(side_effect=views.rare_ranking.RareDayOutOfRange('2026-12-11', '2026-12-24'))
        self.assertEqual(response.status_code, 404)
        self.assertEqual(response.data, {'error': 'out_of_range', 'available_from': '2026-12-11',
                                         'available_to': '2026-12-24'})


class YearReviewApiTests(SimpleTestCase):
    """`/api/year/<年>`：只讀每日預先計好嘅年度回顧。"""

    def _get(self, **patch):
        with mock.patch.object(views.year_review_service, 'load_snapshot', **patch) as load:
            response = views.year_review(RequestFactory().get('/api/year/2026'), year=2026)
        return response, load

    def test_正常回成份回顧同生成時間(self):
        snapshot = {'version': 1, 'year': 2026, 'generated_at': '2026-12-24T19:31:00+00:00',
                    'totals': {'passes': 437694}}
        response, load = self._get(return_value=snapshot)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data, snapshot)
        self.assertEqual(response['X-Year-Review-Generated-At'], '2026-12-24T19:31:00+00:00')
        load.assert_called_once_with(2026)

    def test_未計好回_404(self):
        response, _ = self._get(side_effect=views.year_review_service.SnapshotUnavailable('未生成'))
        self.assertEqual((response.status_code, response.data), (404, {'error': 'year_review_unavailable'}))

    def test_URL_淨係收數字年份(self):
        from django.urls import Resolver404, resolve
        match = resolve('/api/year/2026')
        self.assertEqual((match.url_name, match.kwargs), ('api-year', {'year': 2026}))
        for bad in ('/api/year/abc', '/api/year/', '/api/year/2026/extra'):
            with self.subTest(path=bad), self.assertRaises(Resolver404):
                resolve(bad)
