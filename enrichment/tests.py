import os
import tempfile
import time
from pathlib import Path
from unittest import mock

from django.core.management import call_command
from django.core.management.base import CommandError
from django.test import SimpleTestCase

from src import vrs_lookup
from src.fr24_cooldown import Fr24Cooldown
from src.lookup_attempts import LookupAttempts


class Fr24CooldownTests(SimpleTestCase):
    def test_拒絕查詢後下一輪會沿用冷卻期到期自動重試(self):
        with tempfile.TemporaryDirectory() as directory:
            marker = Path(directory) / 'cooldown'
            for status in (403, 429):
                with self.subTest(status=status):
                    self.assertTrue(Fr24Cooldown(marker).failure('search', status))
                    next_run = Fr24Cooldown(marker)
                    self.assertGreater(next_run.remaining_seconds(), 0)
                    expired = time.time() - next_run.seconds - 1
                    os.utime(marker, (expired, expired))
                    self.assertEqual(next_run.remaining_seconds(), 0)

    def test_各端點各自計連續失敗(self):
        with tempfile.TemporaryDirectory() as directory:
            cooldown = Fr24Cooldown(Path(directory) / 'cooldown')
            self.assertEqual(cooldown.remaining_seconds(), 0)
            self.assertFalse(cooldown.failure('detail', None))
            cooldown.success('detail')
            for _ in range(2):
                self.assertFalse(cooldown.failure('detail', None))
                cooldown.success('search')
            self.assertTrue(cooldown.failure('detail', None))
            self.assertGreater(cooldown.remaining_seconds(), 0)


class LookupAttemptsTests(SimpleTestCase):
    """接收機頁面查唔齊嘅機：頭兩次下一輪再試，之後隔 30 分鐘、再之後每 6 個鐘。"""

    def test_重試愈隔愈耐(self):
        with tempfile.TemporaryDirectory() as directory:
            attempts = LookupAttempts(Path(directory) / 'attempts.json')
            self.assertTrue(attempts.due('87c85e', now=1000))          # 未查過
            attempts.record('87c85e', now=1000)
            self.assertTrue(attempts.due('87c85e', now=1180))          # 第 2 次：下一輪（3 分鐘後）
            attempts.record('87c85e', now=1180)
            self.assertFalse(attempts.due('87c85e', now=1360))         # 第 3 次要隔 30 分鐘
            self.assertEqual(attempts.retry_in('87c85e', now=1360), 1620)
            self.assertTrue(attempts.due('87c85e', now=1180 + 1800))
            attempts.record('87c85e', now=3000)
            self.assertFalse(attempts.due('87c85e', now=3000 + 6 * 3600 - 1))   # 之後每 6 個鐘
            self.assertTrue(attempts.due('87c85e', now=3000 + 6 * 3600))
            self.assertTrue(attempts.due('abc123', now=3000))          # 其他機唔受影響

    def test_存檔讀得返_太舊嘅清走_壞檔當空(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'attempts.json'
            attempts = LookupAttempts(path)
            attempts.record('old', now=0)
            attempts.record('new', now=8 * 86400)
            attempts.save(now=8 * 86400)
            self.assertEqual(LookupAttempts(path).data, {'new': (1, 8 * 86400.0)})
            self.assertEqual([f.name for f in Path(directory).iterdir()], ['attempts.json'])   # 冇留低暫存檔
            path.write_text('{"x": "壞", "y": [1]}', encoding='utf-8')
            self.assertEqual(LookupAttempts(path).data, {})
            path.write_text('唔係 JSON', encoding='utf-8')
            self.assertTrue(LookupAttempts(path).due('87c85e'))


class VrsLookupTests(SimpleTestCase):
    """`src/vrs_lookup.py`：VRS standing-data 補登記同航空公司名（代替查唔到嘅 FR24）。"""

    HEADER = ('\ufeffICAO,Registration,ModelICAO,Manufacturer,Model,ManufacturerAndModel,'
              'IsPrivateOperator,Operator,AirlineCode,SerialNumber,YearBuilt\n')

    def _clone(self, directory):
        root = Path(directory)
        folder = root / 'aircraft' / 'schema-01' / '7' / '78'
        folder.mkdir(parents=True)
        (folder / '789.csv').write_text(
            self.HEADER
            + '7892B0,B-KNB,A20N,Airbus,A320,Airbus A320,0,Hong Kong Express Airways,HKE,1,2025\n'
            + '789001,B-0001,-GND,,,,1,Private,,,\n'
            + '789002,,GLF6,,,,0,"Jet, Inc.",,,\n'
            + '789003,VARIOUS,P8,,,,0,United States Navy,,,\n', encoding='utf-8')
        (root / 'airlines' / 'schema-01').mkdir(parents=True)
        (root / 'airlines' / 'schema-01' / 'airlines.csv').write_text(
            '\ufeffCode,Name,ICAO,IATA,PositioningFlightPattern,CharterFlightPattern\n'
            '1B,Abacus International,,1B,,\n'
            'HKE,Hong Kong Express Airways,HKE,UO,,\n'
            'JFS,Juanda Flying School,JFS,,,\n', encoding='utf-8')
        return root

    def test_callsign_代號(self):
        self.assertEqual(vrs_lookup.designator(' cca123 '), 'CCA')
        for bad in ('JA123A', 'N123AB', 'ANA', 'CC123', '', None, 123):
            self.assertIsNone(vrs_lookup.designator(bad), msg=repr(bad))

    def test_逐架機讀_CSV(self):
        with tempfile.TemporaryDirectory() as directory:
            root = self._clone(directory)
            self.assertEqual(vrs_lookup.aircraft_row(root, '7892b0'),
                             {'registration': 'B-KNB', 'model': 'A20N',
                              'operator': 'Hong Kong Express Airways', 'airline_code': 'HKE'})
            # 私人機唔當有 operator；「-GND」係 VRS 嘅假機型碼
            self.assertEqual(vrs_lookup.aircraft_row(root, '789001'),
                             {'registration': 'B-0001', 'model': None, 'operator': None, 'airline_code': None})
            self.assertEqual(vrs_lookup.aircraft_row(root, '789002')['operator'], 'Jet, Inc.')
            # VRS 嘅「VARIOUS」係佔位字（美國海軍 P-8 全部咁寫），唔好當登記
            self.assertEqual(vrs_lookup.aircraft_row(root, '789003'),
                             {'registration': None, 'model': 'P8',
                              'operator': 'United States Navy', 'airline_code': None})
            # 冇嗰架機、冇嗰個檔、唔係 hex（TIS-B 嘅 ~ 開頭）、未有 clone：全部回 None，唔拋錯
            for icao in ('789fff', 'a00001', '~12345', '', None):
                self.assertIsNone(vrs_lookup.aircraft_row(root, icao), msg=repr(icao))
            self.assertIsNone(vrs_lookup.aircraft_row(root / 'nowhere', '7892b0'))

    def test_airlines_只要有_ICAO_三字代號嘅(self):
        with tempfile.TemporaryDirectory() as directory:
            root = self._clone(directory)
            self.assertEqual(vrs_lookup.load_airlines(root),
                             {'HKE': 'Hong Kong Express Airways', 'JFS': 'Juanda Flying School'})
            self.assertEqual(vrs_lookup.load_airlines(root / 'nowhere'), {})

    def test_歷史夠一致先用歷史寫法_否則用_VRS(self):
        history = {
            'SFJ': {'Starflyer': 990, 'Star Flyer': 10},        # 夠強：用我哋一向嘅寫法
            'QFA': {'Atlas Air': 35, 'Qantas': 24},             # 唔一致：用 VRS
            'TBJ': {'TAG Aviation Asia': 6},                    # 太少：用 VRS
            'ZZZ': {'Somebody': 3},                             # 太少，VRS 又冇：唔入表
        }
        airlines = {'SFJ': 'Star Flyer', 'QFA': 'Qantas', 'TBJ': 'TAG Aviation Asia', 'JFS': 'Juanda Flying School'}
        self.assertEqual(vrs_lookup.build_operator_table(history, airlines), {
            'SFJ': ('Starflyer', 'history'), 'QFA': ('Qantas', 'vrs'),
            'TBJ': ('TAG Aviation Asia', 'vrs'), 'JFS': ('Juanda Flying School', 'vrs')})

    def test_VRS_個名要有旁證先用(self):
        table = {'SFJ': ('Starflyer', 'history'), 'CCA': ('Air China', 'vrs'),
                 'JFS': ('Juanda Flying School', 'vrs'), 'HKE': ('Hong Kong Express', 'history')}
        name = vrs_lookup.operator_name
        self.assertEqual(name(table, 'SFJ42', False, None), ('Starflyer', 'callsign'))
        # 航空自衛隊加油機用 JFS51 做 callsign：VRS 冇航線、機身資料又冇，就唔好當佢係飛行學校
        self.assertEqual(name(table, 'JFS51', False, None), (None, None))
        self.assertEqual(name(table, 'CCA183', True, None), ('Air China', 'callsign-vrs'))
        self.assertEqual(name(table, 'CCA183', False, {'operator': 'Air China', 'airline_code': 'CCA'}),
                         ('Air China', 'callsign-vrs'))
        # callsign 幫唔到手：用機身資料，公司代號認得就用表入面個名（同歷史寫法一致）
        self.assertEqual(name(table, 'B-KNB', False, {'operator': 'Hong Kong Express Airways', 'airline_code': 'HKE'}),
                         ('Hong Kong Express', 'vrs-aircraft'))
        self.assertEqual(name(table, None, False, {'operator': 'TAG Aviation', 'airline_code': None}),
                         ('TAG Aviation', 'vrs-aircraft'))
        self.assertEqual(name(table, 'JFS51', False, {'operator': None, 'airline_code': None}), (None, None))
        self.assertEqual(name({}, 'CCA183', True, None), (None, None))


class BackfillCommandTests(SimpleTestCase):
    """`manage.py browser_bulk_backfill`：script 失敗要交返非 0 結束碼，唔好扮冇事。"""

    def _run(self, returncode):
        with mock.patch('enrichment.management.commands.browser_bulk_backfill.run_script',
                        return_value=mock.Mock(returncode=returncode)) as run:
            call_command('browser_bulk_backfill')
        run.assert_called_once_with('browser_bulk_backfill.py', timeout=None)

    def test_成功冇事_失敗就_raise(self):
        self._run(0)
        with self.assertRaisesMessage(CommandError, '結束碼 1'):
            self._run(1)
