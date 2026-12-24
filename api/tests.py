"""api 純函數 test —— 全部 `SimpleTestCase`，唔掂 DB。

點解一定要 SimpleTestCase：見 `tracking/tests.py` 個 module docstring。
"""

from unittest import mock

from django.core.cache import cache
from django.test import RequestFactory, SimpleTestCase, override_settings
from rest_framework.test import force_authenticate

from api import views
from tracking.services import globe_history, queries, tracks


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


@override_settings(PLANE_HISTORY={})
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
        self.assertEqual(response.data, {'points': [{'ts': 'x'}], 'source': 'raw', 'step': 60})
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


@override_settings(PLANE_HISTORY={})
class TrackSourceApiTests(SimpleTestCase):
    """鏡像嘅舊航跡淨係登入咗先攞到（`globe_history.public` 冇開），未登入同以前一樣得 raw。"""

    PARAMS = {'icao': '86ec12', 'from': '2026-06-01T03:00:00+00:00', 'to': '2026-06-01T03:20:00+00:00'}
    HEATMAP = {'points': [{'ts': 'x'}], 'source': 'heatmap', 'step': 15}

    def setUp(self):
        cache.clear()
        self.addCleanup(cache.clear)

    def _request(self, path, params, user=None):
        request = RequestFactory().get(path, params)
        if user is not None:
            force_authenticate(request, user=user)
        return request

    def test_未登入_mode_係_off_登入咗跟_config_而且唔畀_cache(self):
        with mock.patch.object(tracks, 'get_track', return_value=dict(self.HEATMAP)) as get_track:
            anon = views.aircraft_track(self._request('/api/aircraft/track', self.PARAMS))
            owner = views.aircraft_track(self._request('/api/aircraft/track', self.PARAMS, _OWNER))
        self.assertEqual([call.kwargs for call in get_track.call_args_list], [{'mode': 'off'}, {'mode': 'auto'}])
        icao, start, end = get_track.call_args.args
        self.assertEqual((icao, start.isoformat(), end.isoformat()),
                         ('86ec12', '2026-06-01T03:00:00+00:00', '2026-06-01T03:20:00+00:00'))
        self.assertEqual(owner.data, self.HEATMAP)
        self.assertEqual(owner['Cache-Control'], 'private, no-store')
        self.assertNotIn('Cache-Control', anon)

    def test_未登入真係唔會讀鏡像(self):
        with mock.patch.object(queries, 'query_aircraft_track', return_value=[]), \
                mock.patch.object(globe_history, 'track', side_effect=AssertionError('唔應該讀鏡像')):
            response = views.aircraft_track(self._request('/api/aircraft/track', self.PARAMS))
        self.assertEqual(response.data, {'points': [], 'source': 'none', 'step': None})

    def test_aircraft_同_today_話畀前端知鏡像由幾時開始(self):
        from datetime import date
        payload = {'icao': '86ec12', 'raw_since': '2026-11-24T00:00:00.000000+00:00'}
        row = {'country': '日本', 'operator': 'Peach', 'aircraft_type': 'A320', 'from_airport': '-',
               'to_airport': '-', 'category': 'A3'}
        with mock.patch.object(globe_history, 'first_day', return_value=date(2026, 4, 15)), \
                mock.patch.object(queries, 'query_aircraft', side_effect=lambda *a, **k: dict(payload)), \
                mock.patch.object(queries, 'query_rows', return_value=[row]), \
                mock.patch.object(queries, 'raw_retention_floor_day', return_value='2026-11-24'), \
                mock.patch.object(views, '_is_watched', return_value=False), \
                mock.patch.object(views, '_page_size', return_value=50):
            anon = views.aircraft(self._request('/api/aircraft', {'icao': '86ec12'}))
            owner = views.aircraft(self._request('/api/aircraft', {'icao': '86ec12'}, _OWNER))
            anon_day = views.today(self._request('/api/today', {'day': '2026-06-01'}))
            owner_day = views.today(self._request('/api/today', {'day': '2026-06-01'}, _OWNER))
        self.assertIsNone(anon.data['track_since'])
        self.assertEqual(owner.data['track_since'], '2026-04-15T00:00:00.000000+00:00')
        self.assertIsNone(anon_day.data['track_since_day'])
        self.assertEqual(owner_day.data['track_since_day'], '2026-04-15')
        self.assertEqual((owner_day.data['source'], owner_day.data['raw_since_day']), ('passes', '2026-11-24'))


@override_settings(TRUSTED_PROXIES=frozenset({'10.0.0.2'}), CLIENT_IP_HEADER='HTTP_CF_CONNECTING_IP',
                   PLANE_HISTORY={})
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

    def _data(self, user=None, exact_all=None):
        payload = {'hourly': [1, 2], 'coverage': {'approx': True, 'max': 300.0},
                   'coverage_all': {'approx': True, 'max': 350.0, 'days': 200}}
        request = RequestFactory().get('/api/stats')
        if user is not None:
            force_authenticate(request, user=user)
        with mock.patch.object(views, 'get_stats_section', return_value=(payload, '2026-12-24T00:00:00+00:00')), \
                mock.patch.object(views, 'get_exact_coverage', return_value={'approx': False, 'max': 301.4}), \
                mock.patch.object(views, 'get_exact_coverage_all', return_value=exact_all):
            response = views.stats(request)
        self.assertEqual(response.status_code, 200)
        # cache 入面嗰份係幾個 request 共用嘅，唔可以俾登入版改咗
        self.assertEqual(payload['coverage'], {'approx': True, 'max': 300.0})
        self.assertEqual(payload['coverage_all'], {'approx': True, 'max': 350.0, 'days': 200})
        return response

    def test_未登入係公開版_登入先係真座標版(self):
        exact_all = {'approx': False, 'max': 352.6, 'days': 200}
        public = self._data(exact_all=exact_all)
        self.assertEqual(public.data['coverage'], {'approx': True, 'max': 300.0})
        self.assertEqual(public.data['coverage_all'], {'approx': True, 'max': 350.0, 'days': 200})
        self.assertNotIn('Cache-Control', public)
        owner = self._data(user=_OWNER, exact_all=exact_all)
        self.assertEqual(owner.data['coverage'], {'approx': False, 'max': 301.4})
        self.assertEqual(owner.data['coverage_all'], exact_all)
        self.assertEqual(owner.data['hourly'], [1, 2])
        self.assertEqual(owner['Cache-Control'], 'private, no-store')
        # 未有鏡像（或者舊 snapshot）：全歷史冇真座標版，公開版照留，30 日嗰個照換
        owner = self._data(user=_OWNER)
        self.assertEqual(owner.data['coverage'], {'approx': False, 'max': 301.4})
        self.assertEqual(owner.data['coverage_all'], {'approx': True, 'max': 350.0, 'days': 200})


class ForecastApiTests(SimpleTestCase):
    """`/api/forecast`：只讀 forecast job 寫嘅 JSON；冇資料係 null，唔係錯誤。"""

    HEALTH = {'schema': 1, 'state': 'ok', 'score': 0.97, 'missing': ['ANA1', 'JAL2'], 'missing_total': 2}

    DEST = {'schema': 1, 'generated_at': '2026-12-24T03:00:00Z', 'targets': 35, 'estimated': 34,
            'by_region': {'na': {'route': 33, 'track': 1}}, 'built_hour': 499467, 'day': '2026-12-24',
            'logged_through': '2026-12-23',
            'estimates': {'86ec12|2026-12-23T01:02:03.000004+00:00': ['na', 'route']}}

    def _get(self, docs, user=None, config=None):
        request = RequestFactory().get('/api/forecast')
        if user is not None:
            force_authenticate(request, user=user)
        with mock.patch.object(views.forecast_cache, 'get', side_effect=docs.get) as get, \
                override_settings(PLANE_HISTORY=config or {}):
            response = views.forecast(request)
        # 估目的地未公開：未登入連檔都唔讀
        dest = ['dest'] if user is not None or config else []
        self.assertEqual([call.args[0] for call in get.call_args_list],
                         [*dest, 'health', 'traffic', 'winds', 'passes'])
        self.assertEqual(response.status_code, 200)
        return response

    def test_冇資料回null(self):
        empty = {'health': None, 'traffic': None, 'winds': None, 'passes': None, 'dest': None}
        self.assertEqual(self._get({}).data, empty)
        self.assertEqual(self._get({}, user=_OWNER).data, empty)

    def test_流量預測同高空風原樣交出(self):
        doc = {'schema': 1, 'now_hour': 3, 'today': {'hours': [{'h': 0, 'forecast': 21, 'actual': 19}]}}
        self.assertEqual(self._get({'traffic': doc}).data,
                         {'health': None, 'traffic': doc, 'winds': None, 'passes': None, 'dest': None})
        winds = {'schema': 1, 'bands': [{'alt_ft': 34000, 'speed_kt': 120, 'dir_deg': 250}], 'jet': None}
        public = self._get({'winds': winds})
        self.assertEqual(public.data,
                         {'health': None, 'traffic': None, 'winds': winds, 'passes': None, 'dest': None})
        self.assertNotIn('Cache-Control', public)

    def test_估目的地_未公開就登入先有_淨係摘要(self):
        self.assertIsNone(self._get({'dest': self.DEST}).data['dest'])
        owner = self._get({'dest': self.DEST}, user=_OWNER)
        self.assertEqual(owner.data['dest'], {
            'schema': 1, 'generated_at': '2026-12-24T03:00:00Z', 'targets': 35, 'estimated': 34,
            'by_region': {'na': {'route': 33, 'track': 1}}, 'published': False})
        self.assertEqual(owner['Cache-Control'], 'private, no-store')
        # 公開咗：未登入都有，一樣冇逐個 pass 嘅估計
        public = self._get({'dest': self.DEST}, config={'forecast': {'dest': {'publish': True}}})
        self.assertEqual(public.data['dest'], {**owner.data['dest'], 'published': True})
        self.assertNotIn('Cache-Control', public)
        self.assertIn('estimates', self.DEST)       # cache 入面嗰份冇俾人改

    def test_未見嘅常客登入先有(self):
        public = self._get({'health': self.HEALTH})
        self.assertEqual(public.data['health'], {'schema': 1, 'state': 'ok', 'score': 0.97, 'missing_total': 2})
        self.assertNotIn('Cache-Control', public)
        owner = self._get({'health': self.HEALTH}, user=_OWNER)
        self.assertEqual(owner.data['health']['missing'], ['ANA1', 'JAL2'])
        self.assertEqual(owner['Cache-Control'], 'private, no-store')
        self.assertIn('missing', self.HEALTH)       # cache 入面嗰份冇俾人改

    def test_飛過預告登入先有(self):
        # 列嘅係符合 push 規則嘅班次（即係用戶留意緊邊啲機）：未登入成段唔畀
        doc = {'schema': 1, 'rules': ['HK Express'], 'regulars_next': 310,
               'items': [{'callsign': 'HKE890', 'eta': '2026-12-24T04:37:00Z', 'status': 'upcoming'}]}
        self.assertIsNone(self._get({'passes': doc}).data['passes'])
        owner = self._get({'passes': doc}, user=_OWNER)
        self.assertEqual(owner.data['passes'], doc)
        self.assertEqual(owner['Cache-Control'], 'private, no-store')


class DestEstimateApiTests(SimpleTestCase):
    """單機頁嘅 pass 行：冇航線先加 `dest_est`（估計目的地區域）；未公開（影子期）登入咗先有。"""

    FIRST = '2026-12-23T01:02:03.000004+00:00'
    DOC = {'schema': 1, 'estimates': {f'86ec12|{FIRST}': ['na', 'route'], '86ec12|routed': ['cn', 'track']}}
    PUBLISHED = {'forecast': {'dest': {'publish': True}}}
    EST = {'region': 'na', 'source': 'route'}

    def _rows(self):
        return [{'first_seen': self.FIRST, 'to_airport': None, 'flight': 'CPA450'},
                {'first_seen': 'routed', 'to_airport': 'Seoul (ICN)', 'flight': 'KAL1'},
                {'first_seen': '2026-12-22T00:00:00.000000+00:00', 'to_airport': None, 'flight': 'UNK1'}]

    def _call(self, name, user=None, config=None, doc=DOC):
        """`name` 係 'aircraft'（第一頁跟 /api/aircraft 返）或者 'aircraft_passes'。回 (response, 啲行, get)。"""
        request = RequestFactory().get(f'/api/{name}', {'icao': '86EC12'})
        if user is not None:
            force_authenticate(request, user=user)
        with mock.patch.object(queries, 'query_aircraft',
                               side_effect=lambda *a, **k: {'icao': '86EC12', 'passes': self._rows()}), \
                mock.patch.object(queries, 'query_aircraft_passes',
                                  side_effect=lambda *a, **k: {'rows': self._rows(), 'total': 3}), \
                mock.patch.object(views.forecast_cache, 'get', return_value=doc) as get, \
                mock.patch.object(views, '_is_watched', return_value=False), \
                mock.patch.object(views, '_page_size', return_value=50), \
                mock.patch.object(views.tracks, 'track_since', return_value=None), \
                override_settings(PLANE_HISTORY=config or {}):
            response = getattr(views, name)(request)
        self.assertEqual(response.status_code, 200)
        return response, response.data['passes' if name == 'aircraft' else 'rows'], get

    def test_未公開_未登入乜都冇_登入先有(self):
        for name in ('aircraft', 'aircraft_passes'):
            with self.subTest(view=name):
                response, rows, get = self._call(name)
                self.assertEqual(rows, self._rows())
                get.assert_not_called()                     # 連檔都唔讀
                self.assertNotIn('Cache-Control', response)
                response, rows, get = self._call(name, user=_OWNER)
                self.assertEqual(rows[0]['dest_est'], self.EST)
                self.assertEqual(rows[0]['to_airport'], None)           # 估計係另一個欄位
                self.assertEqual(rows[1:], self._rows()[1:])            # 有真航線嗰行、冇估計嗰行：照舊
                # 同未登入嘅回應唔同：唔畀中途 cache 存低
                self.assertEqual(response['Cache-Control'], 'private, no-store')

    def test_公開咗_邊個都有_唔使特別標cache(self):
        for name in ('aircraft', 'aircraft_passes'):
            for user in (None, _OWNER):
                with self.subTest(view=name, user=user):
                    response, rows, _get = self._call(name, user=user, config=self.PUBLISHED)
                    self.assertEqual(rows[0]['dest_est'], self.EST)
                    self.assertNotIn('dest_est', rows[1])
                    self.assertNotIn('Cache-Control', response)

    def test_冇資料或者冇估到_回應同以前一樣(self):
        for doc in (None, {'schema': 1, 'estimates': {}}):
            response, rows, _get = self._call('aircraft_passes', user=_OWNER, doc=doc)
            self.assertEqual(rows, self._rows())
            self.assertNotIn('Cache-Control', response)

    def test_冇呢架機照回404(self):
        with mock.patch.object(queries, 'query_aircraft', return_value=None), \
                mock.patch.object(views, '_page_size', return_value=50), \
                mock.patch.object(views.forecast_cache, 'get') as get:
            response = views.aircraft(RequestFactory().get('/api/aircraft', {'icao': 'zzzzzz'}))
        self.assertEqual(response.status_code, 404)
        get.assert_not_called()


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
