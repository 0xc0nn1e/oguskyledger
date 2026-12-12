"""api 純函數 test —— 全部 `SimpleTestCase`，唔掂 DB。

點解一定要 SimpleTestCase：見 `tracking/tests.py` 個 module docstring。
"""

from django.test import RequestFactory, SimpleTestCase

from api import views


class DayParamTests(SimpleTestCase):
    """`?day=` 唔係真日子就回 400：以前會喺 jst_day_utc_bounds() raise，變 500。"""

    def test_壞日子回_400_唔會掂_DB(self):
        factory = RequestFactory()
        for view, path in ((views.today, '/api/today'), (views.summary, '/api/summary')):
            for bad in ('abc', '2026-13-01', '2026-02-30', '20261212', '2026-W50-6', '2026-12-1',
                        '2026-12-12\n', '２０２６-１２-１２', "2026-12-12' OR 1=1 --"):
                with self.subTest(path=path, day=bad):
                    response = view(factory.get(path, {'day': bad}))
                    self.assertEqual(response.status_code, 400)
                    self.assertEqual(response.data, {'error': 'bad_day'})

    def test_真日子照用_冇就用今日(self):
        factory = RequestFactory()
        self.assertEqual(views._day_param(factory.get('/api/today', {'day': '2028-02-29'})),
                         '2028-02-29')
        today = views._day_param(factory.get('/api/today'))
        self.assertRegex(today, r'^\d{4}-\d{2}-\d{2}$')
