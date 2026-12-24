"""接收機 heatmap 歷史（globe_history）嘅 test —— 全部 `SimpleTestCase`，唔掂 DB、唔掂網絡。

同 `tracking/tests.py` 一樣唔可以改做 `TestCase`（會試 create test database）。接收機用假 fetch、
時間用假 clock、檔案全部寫喺 tempdir；入面嘅座標全部係作出嚟嘅。
"""

import fcntl
import gzip
import json
import os
import struct
import tempfile
from datetime import date, datetime, timedelta, timezone
from io import StringIO
from pathlib import Path
from unittest import mock

from django.core.management import call_command
from django.core.management.base import CommandError
from django.test import SimpleTestCase, override_settings

from tracking.management.commands import healthcheck_alert
from tracking.management.commands import sync_globe_history as sync_command
from tracking.services import (
    coverage_history,
    globe_heatmap,
    globe_history,
    globe_sync,
    queries,
    tracks,
)
from tracking.services.globe_heatmap import INFO_FLAG, MAGIC, NON_ICAO, RECORD, HeatmapFormatError

UTC = timezone.utc
DAY = date(2026, 12, 21)
SLOT24 = datetime(2026, 12, 21, 12, 0, tzinfo=UTC)      # DAY 嘅 slot 24 開始


def _i32(value):
    """無符號 32 bit → `struct 'i'` 收得嘅有符號數。"""
    return value - (1 << 32) if value >= (1 << 31) else value


def _marker(ts_ms, interval_ms=15000):
    return RECORD.pack(MAGIC, _i32(ts_ms >> 32), _i32(ts_ms & 0xFFFFFFFF), interval_ms, 0)


def _pos(icao, lat, lon, alt=1200, gs=4500, addrtype=0, non_icao=False):
    """位置筆。alt 係檔入面嘅值（ft ÷ 25；-123 地面、-124 冇），gs 係節 × 10（-1 無效）。"""
    hx = icao | (NON_ICAO if non_icao else 0) | (addrtype << 27)
    return RECORD.pack(_i32(hx), round(lat * 1e6), round(lon * 1e6), alt, gs)


def _info(icao, callsign, squawk):
    return struct.pack('<ii8s', icao, INFO_FLAG + squawk, callsign.encode('ascii').ljust(8))


def heatmap_file(slices, with_index=True):
    """`[(ts_ms, [筆…])]` → 未壓縮嘅 heatmap bytes（index ＋ 時間片標記 ＋ 筆）。"""
    body, marker_at = [], []
    count = len(slices) if with_index else 0
    for ts_ms, records in slices:
        marker_at.append(count)
        body.append(_marker(ts_ms))
        body.extend(records)
        count += 1 + len(records)
    index = b''.join(RECORD.pack(at, 0, 0, 0, 0) for at in marker_at) if with_index else b''
    return index + b''.join(body)


def _ms(dt):
    return int(dt.timestamp() * 1000)


def slot_file(start, aircraft=((0xABC123, 35.0, 139.0),), slices=3):
    """一個合格嘅 slot（gzip）：由 start 起每 15 秒一個時間片，每片每架機一筆位置。"""
    data = []
    for i in range(slices):
        ts = start + timedelta(seconds=15 * i)
        data.append((_ms(ts), [_pos(icao, lat + i * 0.01, lon + i * 0.01) for icao, lat, lon in aircraft]))
    return gzip.compress(heatmap_file(data), mtime=0)


class GlobeHeatmapFormatTests(SimpleTestCase):
    def test_index_筆唔會當位置_新舊格式都解到(self):
        slices = [(_ms(SLOT24), [_pos(0xABC123, 35.5, 139.5)]),
                  (_ms(SLOT24) + 15000, [_pos(0xABC123, 35.6, 139.6), _pos(0x123456, 34.0, 138.0)])]
        raw = heatmap_file(slices)
        rows = list(globe_heatmap.positions(raw))
        self.assertEqual(len(rows), 3)                      # 2 筆 index（lat = lon = 0）唔計
        self.assertEqual([r[1] for r in rows], [0xABC123, 0xABC123, 0x123456])
        self.assertEqual(rows[0][0], SLOT24.timestamp())
        self.assertEqual(rows[1][0], SLOT24.timestamp() + 15)
        info = globe_heatmap.summary(raw)
        self.assertEqual((info['entries'], info['index'], info['slices'], info['index_errors']), (7, 2, 2, 0))
        self.assertEqual((info['positions'], info['infos'], info['aircraft'], info['interval_ms']), (3, 0, 2, 15000))
        self.assertEqual((info['first_ts'], info['last_ts']), (SLOT24.timestamp(), SLOT24.timestamp() + 15))
        old = heatmap_file(slices, with_index=False)        # 舊版 readsb 冇 index
        self.assertEqual(list(globe_heatmap.positions(old)), rows)
        self.assertEqual(globe_heatmap.summary(old)['index'], 0)

    def test_index_指錯位會計入_index_errors(self):
        raw = bytearray(heatmap_file([(_ms(SLOT24), [_pos(0xABC123, 35.5, 139.5)])]))
        raw[0:4] = struct.pack('<i', 1)                     # 應該指住第 1 筆（標記），改成指住位置筆……
        self.assertEqual(globe_heatmap.summary(bytes(raw))['index_errors'], 0)
        raw[0:4] = struct.pack('<i', 2)
        self.assertEqual(globe_heatmap.summary(bytes(raw))['index_errors'], 1)
        raw[0:4] = struct.pack('<i', 99)                    # 指出界
        self.assertEqual(globe_heatmap.summary(bytes(raw))['index_errors'], 1)

    def test_標記時間_低_32_bit_過咗_2_31_都還原到(self):
        ts_ms = (418 << 32) | 0x90000000                    # 低 32 bit pack 咗做負 int32
        raw = heatmap_file([(ts_ms, [_pos(0xABC123, 35.5, 139.5)])])
        self.assertLess(struct.unpack_from('<i', raw, 16 + 8)[0], 0)
        self.assertEqual(next(globe_heatmap.positions(raw))[0], ts_ms / 1000)
        self.assertEqual(globe_heatmap.summary(raw)['first_ts'], ts_ms / 1000)

    def test_info_筆出_callsign_同_squawk_唔會當位置(self):
        raw = heatmap_file([(_ms(SLOT24), [_info(0xABC123, 'JAL123', 2345), _pos(0xABC123, 35.5, 139.5),
                                           _info(0x123456, '', 7700)])])
        self.assertEqual(len(list(globe_heatmap.positions(raw))), 1)
        self.assertEqual(list(globe_heatmap.callsigns(raw)),
                         [(SLOT24.timestamp(), 0xABC123, 'JAL123', '2345'), (SLOT24.timestamp(), 0x123456, '', '7700')])
        self.assertEqual(list(globe_heatmap.callsigns(raw, want=0x123456)),
                         [(SLOT24.timestamp(), 0x123456, '', '7700')])
        self.assertEqual(globe_heatmap.summary(raw)['infos'], 2)

    def test_南半球西半球嘅負座標唔會被當_info(self):
        raw = heatmap_file([(_ms(SLOT24), [_pos(0xABC123, -33.9, -70.5)])])
        (row,) = globe_heatmap.positions(raw)
        self.assertEqual((row[2], row[3]), (-33.9, -70.5))
        self.assertEqual(list(globe_heatmap.callsigns(raw)), [])

    def test_高度同速度嘅特別值(self):
        raw = heatmap_file([(_ms(SLOT24), [
            _pos(0x000001, 35.0, 139.0, alt=-123, gs=120), _pos(0x000002, 35.0, 139.0, alt=-124, gs=-1),
            _pos(0x000003, 35.0, 139.0, alt=1600, gs=6719), _pos(0x000004, 35.0, 139.0, alt=-20, gs=0)])])
        rows = {r[1]: r for r in globe_heatmap.positions(raw)}
        self.assertEqual(rows[1][4:7], (None, 12.0, True))          # 地面：冇高度、ground=True
        self.assertEqual(rows[2][4:7], (None, None, False))         # 冇高度、速度無效
        self.assertEqual(rows[3][4:7], (40000, 671.9, False))
        self.assertEqual(rows[4][4:7], (-500, 0.0, False))          # 負高度（低過海平面）照出

    def test_地址類型同非_ICAO_地址(self):
        raw = heatmap_file([(_ms(SLOT24), [_pos(0xABC123, 35.0, 139.0, addrtype=17),
                                           _pos(0xABC123, 35.0, 139.0, non_icao=True),
                                           _pos(0x123456, 35.0, 139.0, addrtype=5)])])
        self.assertLess(struct.unpack_from('<i', raw, 32)[0], 0)    # bit 31 起咗：int32 係負數
        first, second, third = globe_heatmap.positions(raw)
        self.assertEqual((first[1], first[7]), (0xABC123, 17))
        self.assertEqual((second[1], second[7]), (NON_ICAO | 0xABC123, 0))
        self.assertEqual((third[1], third[7]), (0x123456, 5))
        self.assertEqual(globe_heatmap.icao_str(first[1]), 'abc123')
        self.assertEqual(globe_heatmap.icao_str(second[1]), '~abc123')
        self.assertEqual(globe_heatmap.summary(raw)['addrtypes'], {'0': 1, '5': 1, '17': 1})
        self.assertEqual(globe_heatmap.summary(raw)['aircraft'], 3)  # 同一個 24 bit 地址，ICAO 同非 ICAO 係兩架
        for text in ('abc123', '~abc123', '00000f'):
            self.assertEqual(globe_heatmap.icao_str(globe_heatmap.hex_key(text)), text)
        self.assertEqual(globe_heatmap.hex_key(' ~ABC123 '), NON_ICAO | 0xABC123)
        for bad in ('xyz123', '', None, 'abc12', 'abc1234', "abc123' OR 1=1", '~~abc123', '0xabc1'):
            self.assertIsNone(globe_heatmap.hex_key(bad), bad)

    def test_want_淨係出嗰架機_座標出界嘅筆跳過(self):
        raw = heatmap_file([(_ms(SLOT24), [_pos(0xABC123, 35.0, 139.0), _pos(0x123456, 34.0, 138.0),
                                           _pos(0x123456, 91.0, 138.0), _pos(0x123456, 34.0, 181.0)])])
        self.assertEqual([r[1] for r in globe_heatmap.positions(raw, want=0x123456)], [0x123456])
        self.assertEqual(len(list(globe_heatmap.positions(raw))), 2)

    def test_壞檔一律_HeatmapFormatError(self):
        good = gzip.compress(heatmap_file([(_ms(SLOT24), [_pos(0xABC123, 35.0, 139.0)])]))
        self.assertEqual(len(globe_heatmap.gunzip(good)), 48)
        for bad in (good[:-6], good[:20], b'not gzip at all', b'', gzip.compress(b'x' * 17), gzip.compress(b''),
                    good[:-1] + bytes([good[-1] ^ 0xFF])):       # 最後一個：長度欄俾人改咗
            with self.assertRaises(HeatmapFormatError):
                globe_heatmap.gunzip(bad)
        with mock.patch.object(globe_heatmap, 'MAX_RAW_BYTES', 32), self.assertRaises(HeatmapFormatError):
            globe_heatmap.gunzip(good)                           # 解壓後太大
        two = gzip.compress(b'a' * 16) + gzip.compress(b'b' * 16)    # 兩個 gzip member 駁埋都讀得
        self.assertEqual(globe_heatmap.gunzip(two), b'a' * 16 + b'b' * 16)

    def test_check_slot_時間片要屬於嗰個半小時(self):
        raw = heatmap_file([(_ms(SLOT24) + 15000 * i, [_pos(0xABC123, 35.0, 139.0)]) for i in range(3)])
        self.assertEqual(globe_heatmap.check_slot(raw, SLOT24.timestamp())['slices'], 3)
        for wrong in (SLOT24 - timedelta(minutes=30), SLOT24 + timedelta(minutes=30), SLOT24 + timedelta(days=1)):
            with self.assertRaises(HeatmapFormatError):
                globe_heatmap.check_slot(raw, wrong.timestamp())
        with self.assertRaises(HeatmapFormatError):              # 得 index、冇時間片標記
            globe_heatmap.check_slot(RECORD.pack(1, 0, 0, 0, 0) * 3, SLOT24.timestamp())
        late = heatmap_file([(_ms(SLOT24) + 1795_000, []), (_ms(SLOT24) + 1900_000, [])])
        with self.assertRaises(HeatmapFormatError):              # 尾嗰片已經係下一個半小時
            globe_heatmap.check_slot(late, SLOT24.timestamp())


class GlobeHistoryLayoutTests(SimpleTestCase):
    def test_路徑同_slot_換算(self):
        root = Path('/x/mirror')
        self.assertEqual(globe_history.slot_path(DAY, 24, root), root / '2026/12/21/heatmap/24.bin.ttf')
        self.assertEqual(globe_history.slot_path(date(2026, 4, 5), 3, root), root / '2026/04/05/heatmap/03.bin.ttf')
        self.assertEqual(globe_history.slot_start(DAY, 24), SLOT24)
        for slot in (0, 1, 24, 47):
            start = globe_history.slot_start(DAY, slot)
            self.assertEqual(globe_history.slot_of(start), (DAY, slot))
            self.assertEqual(globe_history.slot_of(start + timedelta(minutes=29, seconds=59)), (DAY, slot))
        jst = timezone(timedelta(hours=9))                  # 其他時區嘅時間都係計 UTC 日
        self.assertEqual(globe_history.slot_of(datetime(2026, 12, 22, 8, 40, tzinfo=jst)), (DAY, 47))

    def test_slots_between_跨半小時_跨日_界線(self):
        between = globe_history.slots_between
        self.assertEqual(between(SLOT24 + timedelta(minutes=5), SLOT24 + timedelta(minutes=10)), [(DAY, 24)])
        self.assertEqual(between(SLOT24 + timedelta(minutes=25), SLOT24 + timedelta(minutes=65)),
                         [(DAY, 24), (DAY, 25), (DAY, 26)])
        self.assertEqual(between(datetime(2026, 12, 21, 23, 50, tzinfo=UTC), datetime(2026, 12, 22, 0, 10, tzinfo=UTC)),
                         [(DAY, 47), (date(2026, 12, 22), 0)])
        # 尾啱啱喺界線：嗰一刻屬於下一個 slot，所以要包埋
        self.assertEqual(between(SLOT24, SLOT24 + timedelta(minutes=30)), [(DAY, 24), (DAY, 25)])
        self.assertEqual(between(SLOT24, SLOT24), [(DAY, 24)])
        self.assertEqual(len(between(SLOT24, SLOT24 + timedelta(hours=12))), 25)

    def test_have_slots_淨係認_NN_bin_ttf(self):
        with tempfile.TemporaryDirectory() as d:
            self.assertEqual(globe_history.have_slots(DAY, d), set())
            folder = globe_history.day_dir(DAY, d)
            folder.mkdir(parents=True)
            for name in ('00.bin.ttf', '47.bin.ttf', '48.bin.ttf', '7.bin.ttf', '.05-abc.tmp', '05.bin.ttf.bak', 'x'):
                (folder / name).write_bytes(b'x')
            self.assertEqual(globe_history.have_slots(DAY, d), {0, 47})
            self.assertEqual(globe_history.mirror_days(d), [DAY])
            (Path(d) / '2026' / '12' / '99' / 'heatmap').mkdir(parents=True)     # 唔係日子嘅目錄唔理
            (Path(d) / '2026' / '12' / '20' / 'heatmap').mkdir(parents=True)     # 空目錄唔算有檔
            self.assertEqual(globe_history.mirror_days(d), [DAY])
            sig = globe_history.day_signature(DAY, d)
            self.assertEqual(sig[:2], [2, 2])
            (folder / '01.bin.ttf').write_bytes(b'xyz')
            self.assertEqual(globe_history.day_signature(DAY, d)[:2], [3, 5])
            self.assertEqual(globe_history.mirror_extent(d),
                             (DAY, datetime(2026, 12, 22, 0, 0, tzinfo=UTC), 1, 3))
        self.assertEqual(globe_history.mirror_extent(d), (None, None, 0, 0))

    def test_狀態檔_壞咗當空_寫入係原子(self):
        with tempfile.TemporaryDirectory() as d:
            self.assertEqual(globe_history.load_state(d), globe_history.empty_state())
            state = globe_history.empty_state()
            state['absent']['2026-12-21'] = [3, 4]
            state['bad']['2026-12-21'] = {'7': 'gzip 壞咗'}
            globe_history.save_state(state, d)
            self.assertEqual(globe_history.load_state(d), state)
            self.assertEqual(os.listdir(d), [globe_history.STATE_NAME])          # 冇留低暫存檔
            self.assertIn('gzip 壞咗', (Path(d) / globe_history.STATE_NAME).read_text(encoding='utf-8'))
            self.assertEqual(globe_history.settled_slots(state, DAY), {3, 4, 7})
            self.assertEqual(globe_history.settled_slots(state, DAY, include_bad=False), {3, 4})
            self.assertEqual(globe_history.settled_slots(state, date(2026, 12, 20)), set())
            for junk in ('{broken', '[]', '{"version": 99, "absent": {}, "bad": {}}', '{"version": 1, "absent": []}'):
                (Path(d) / globe_history.STATE_NAME).write_text(junk, encoding='utf-8')
                self.assertEqual(globe_history.load_state(d), globe_history.empty_state())
            with mock.patch.object(globe_history.os, 'replace', side_effect=OSError('disk full')), \
                    self.assertRaises(OSError):
                globe_history.save_state(state, d)
            self.assertEqual(os.listdir(d), [globe_history.STATE_NAME])          # 寫唔成：舊檔照留、冇暫存檔

    def test_write_slot_唔覆寫_寫唔成唔留半個檔(self):
        with tempfile.TemporaryDirectory() as d:
            path = globe_history.write_slot(DAY, 24, b'first', d)
            self.assertEqual(path.read_bytes(), b'first')
            self.assertEqual(globe_history.write_slot(DAY, 24, b'second', d).read_bytes(), b'first')
            with mock.patch.object(globe_history.os, 'replace', side_effect=OSError('disk full')), \
                    self.assertRaises(OSError):
                globe_history.write_slot(DAY, 25, b'x', d)
            self.assertEqual(os.listdir(path.parent), ['24.bin.ttf'])
            (path.parent / '.26-abc.tmp').write_bytes(b'half')                   # 俾人 kill 咗留低嘅暫存檔
            (Path(d) / '.mirror-state-abc.tmp').write_bytes(b'half')
            self.assertEqual(globe_history.cleanup_tmp(d), 2)
            self.assertEqual(os.listdir(path.parent), ['24.bin.ttf'])

    def test_complete_days_要_48_格全部搞掂(self):
        with tempfile.TemporaryDirectory() as d:
            for slot in range(48):
                if slot not in (5, 6):
                    globe_history.write_slot(DAY, slot, b'x', d)
            globe_history.write_slot(date(2026, 12, 22), 0, b'x', d)
            state = globe_history.empty_state()
            self.assertEqual(globe_history.complete_days(d, state), [])
            state['absent']['2026-12-21'] = [5]
            state['bad']['2026-12-21'] = {'6': 'gzip 壞咗'}
            self.assertEqual(globe_history.complete_days(d, state), [DAY])
            state['absent']['2026-12-20'] = list(range(48))                      # 成日都冇檔：唔算
            self.assertEqual(globe_history.complete_days(d, state), [DAY])
            globe_history.save_state(state, d)
            self.assertEqual(globe_history.complete_days(d), [DAY])              # 冇畀 state 就自己讀

    def test_first_day_跟狀態檔_mtime_變先再讀(self):
        with tempfile.TemporaryDirectory() as d:
            self.assertIsNone(globe_history.first_day(d))
            state = globe_history.empty_state()
            state['first_day'] = '2026-04-15'
            globe_history.save_state(state, d)
            self.assertEqual(globe_history.first_day(d), date(2026, 4, 15))
            with mock.patch.object(globe_history, 'load_state', side_effect=AssertionError('唔應該再讀')):
                self.assertEqual(globe_history.first_day(d), date(2026, 4, 15))
            state['first_day'] = None
            globe_history.save_state(state, d)
            os.utime(Path(d) / globe_history.STATE_NAME, ns=(1, 1))              # 保證 mtime 唔同
            self.assertIsNone(globe_history.first_day(d))


class GlobeHistoryReadTests(SimpleTestCase):
    def _mirror(self, d):
        other = (0x123456, 34.0, 138.0)
        globe_history.write_slot(DAY, 24, slot_file(SLOT24, ((0xABC123, 35.0, 139.0), other), slices=4), d)
        globe_history.write_slot(DAY, 26, slot_file(SLOT24 + timedelta(minutes=60), ((0xABC123, 36.0, 140.0),)), d)

    def test_track_淨係出目標機同窗口內嘅點(self):
        with tempfile.TemporaryDirectory() as d:
            self._mirror(d)
            points, info = globe_history.track('ABC123', SLOT24 + timedelta(seconds=15), SLOT24 + timedelta(minutes=61), d)
            self.assertEqual(info, {'slots': 3, 'files': 2})                     # slot 25 冇檔
            self.assertEqual([p['ts'] for p in points], [
                '2026-12-21T12:00:15.000000+00:00', '2026-12-21T12:00:30.000000+00:00',
                '2026-12-21T12:00:45.000000+00:00', '2026-12-21T13:00:00.000000+00:00',
                '2026-12-21T13:00:15.000000+00:00', '2026-12-21T13:00:30.000000+00:00'])
            self.assertTrue(all(len(p['ts']) == 32 for p in points))            # 同 seen_at 一樣嘅寫法
            self.assertEqual(set(points[0]), {'ts', 'alt', 'gs', 'lat', 'lon'})
            self.assertEqual((points[0]['alt'], points[0]['gs']), (30000, 450.0))
            self.assertAlmostEqual(points[0]['lat'], 35.01)
            self.assertAlmostEqual(points[3]['lat'], 36.0)
            self.assertEqual(globe_history.track('ffffff', SLOT24, SLOT24 + timedelta(minutes=5), d),
                             ([], {'slots': 1, 'files': 1}))
            self.assertEqual(globe_history.track('唔係 hex', SLOT24, SLOT24 + timedelta(minutes=5), d),
                             ([], {'slots': 1, 'files': 0}))

    def test_壞檔當冇檔_唔會_raise(self):
        with tempfile.TemporaryDirectory() as d:
            self._mirror(d)
            globe_history.slot_path(DAY, 24, d).write_bytes(b'broken')
            points, info = globe_history.track('abc123', SLOT24, SLOT24 + timedelta(minutes=61), d)
            self.assertEqual(info, {'slots': 3, 'files': 1})
            self.assertEqual(len(points), 3)
            self.assertEqual(len(list(globe_history.day_raws(DAY, d))), 1)
            with self.assertRaises(HeatmapFormatError):
                globe_history.read_slot(DAY, 24, d)
            self.assertIsNone(globe_history.read_slot(DAY, 30, d))

    def test_iter_positions_出晒所有機(self):
        with tempfile.TemporaryDirectory() as d:
            self._mirror(d)
            rows = list(globe_history.iter_positions(SLOT24, SLOT24 + timedelta(seconds=20), d))
            self.assertEqual([(r[0] - SLOT24.timestamp(), r[1]) for r in rows],
                             [(0, 0xABC123), (0, 0x123456), (15, 0xABC123), (15, 0x123456)])


class TrackSourceTests(SimpleTestCase):
    """`tracks.get_track`：成個 pass 只揀一個來源（raw 或者鏡像），唔會溝埋。"""

    START, END = SLOT24 + timedelta(seconds=40), SLOT24 + timedelta(minutes=2)
    RAW = [{'ts': '2026-12-21T12:00:50.123456+00:00', 'alt': 30000.0, 'gs': 450.0, 'lat': 35.0, 'lon': 139.0},
           {'ts': '2026-12-21T12:01:50.123456+00:00', 'alt': 30100.0, 'gs': 451.0, 'lat': 35.1, 'lon': 139.1}]

    def _track(self, d, raw, mode='auto', end=None):
        with mock.patch.object(globe_history, 'MIRROR_DIR', Path(d)), \
                mock.patch.object(queries, 'query_aircraft_track', return_value=list(raw)) as query:
            result = tracks.get_track('abc123', self.START, end or self.END, mode)
        return result, query

    def test_raw_冇就用鏡像_頭一格放寬_15_秒(self):
        with tempfile.TemporaryDirectory() as d:
            globe_history.write_slot(DAY, 24, slot_file(SLOT24, slices=8), d)       # 12:00:00 … 12:01:45
            result, query = self._track(d, [])
            self.assertEqual((result['source'], result['step']), ('heatmap', 15))
            # pass 由 12:00:40 起，12:00:30 嗰個時間片（蓋住 :30–:45）都要
            self.assertEqual([p['ts'][11:19] for p in result['points']],
                             ['12:00:30', '12:00:45', '12:01:00', '12:01:15', '12:01:30', '12:01:45'])
            self.assertEqual(set(result['points'][0]), {'ts', 'alt', 'gs', 'lat', 'lon'})
            # 交畀 SQL 嘅界線一定係 32 個字、6 位微秒（seen_at 嘅 collation，睇 raw_archive.iso_bound）
            query.assert_called_once_with('abc123', '2026-12-21T12:00:40.000000+00:00',
                                          '2026-12-21T12:02:00.000000+00:00')

    def test_兩邊都冇就係_none(self):
        with tempfile.TemporaryDirectory() as d:
            result, _ = self._track(d, [])
            self.assertEqual(result, {'points': [], 'source': 'none', 'step': None})
            globe_history.write_slot(DAY, 24, slot_file(SLOT24, ((0x123456, 34.0, 138.0),)), d)    # 得第二架機
            self.assertEqual(self._track(d, [])[0]['source'], 'none')

    def test_raw_有嘅時候_鏡像要齊而且唔少過_raw_先用(self):
        with tempfile.TemporaryDirectory() as d:
            globe_history.write_slot(DAY, 24, slot_file(SLOT24, slices=8), d)
            result, _ = self._track(d, self.RAW)
            self.assertEqual((result['source'], result['step'], len(result['points'])), ('heatmap', 15, 6))
            # 窗口伸到下一個半小時，而嗰個 slot 未抄到：用返 raw，唔好畫半條
            result, _ = self._track(d, self.RAW, end=SLOT24 + timedelta(minutes=31))
            self.assertEqual((result['source'], result['step'], result['points']), ('raw', 60, self.RAW))
            # 鏡像嘅位置少過 raw 有座標嘅樣本：用返 raw
            result, _ = self._track(d, self.RAW * 4)
            self.assertEqual((result['source'], len(result['points'])), ('raw', 8))
            # 冇定位嘅機：鏡像冇佢嘅點，raw 得高度同速度 → raw
            blind = [dict(p, lat=None, lon=None) for p in self.RAW]
            globe_history.write_slot(DAY + timedelta(days=1), 24,
                                     slot_file(SLOT24 + timedelta(days=1), ((0x123456, 34.0, 138.0),)), d)
            with mock.patch.object(self, 'START', self.START + timedelta(days=1)):
                result, _ = self._track(d, blind, end=self.END + timedelta(days=1))
            self.assertEqual((result['source'], result['points']), ('raw', blind))

    def test_用鏡像嗰陣_raw_冇座標同頭尾之外嘅樣本照留(self):
        def raw(clock, lat=35.5):
            return {'ts': f'2026-12-21T12:{clock}+00:00', 'alt': 1000.0, 'gs': 200.0,
                    'lat': lat, 'lon': None if lat is None else 139.5}
        with tempfile.TemporaryDirectory() as d:
            globe_history.write_slot(DAY, 24, slot_file(SLOT24, slices=8), d)       # 12:00:00 … 12:01:45
            samples = [raw('00:20.500000'),             # 鏡像第一點（12:00:30）之前：留
                       raw('00:50.250000', lat=None),   # 中間、冇座標：留（淨係 profile 用到）
                       raw('01:20.250000'),             # 中間、有座標：鏡像已經有更密嘅，唔要
                       raw('01:55'),                    # 最後一個時間片（01:45–02:00）入面：唔要，費事條線向後跳
                       raw('02:00.000000'),             # 過咗最後一個時間片：留
                       raw('02:30.750000', lat=None)]   # 尾段冇座標：留
            result, _ = self._track(d, samples, end=SLOT24 + timedelta(minutes=3))
            self.assertEqual(result['source'], 'heatmap')
            self.assertEqual([(p['ts'][14:19], p['lat'] is not None, p['alt']) for p in result['points']], [
                ('00:20', True, 1000.0), ('00:30', True, 30000), ('00:45', True, 30000), ('00:50', False, 1000.0),
                ('01:00', True, 30000), ('01:15', True, 30000), ('01:30', True, 30000), ('01:45', True, 30000),
                ('02:00', True, 1000.0), ('02:30', False, 1000.0)])

    def test_fallback_同_off(self):
        with tempfile.TemporaryDirectory() as d:
            globe_history.write_slot(DAY, 24, slot_file(SLOT24, slices=8), d)
            self.assertEqual(self._track(d, self.RAW, mode='fallback')[0]['source'], 'raw')
            self.assertEqual(self._track(d, [], mode='fallback')[0]['source'], 'heatmap')
            with mock.patch.object(globe_history, 'track', side_effect=AssertionError('off 唔應該讀鏡像')):
                self.assertEqual(self._track(d, self.RAW, mode='off')[0]['source'], 'raw')
                self.assertEqual(self._track(d, [], mode='off')[0], {'points': [], 'source': 'none', 'step': None})

    def test_鏡像嘅高度同速度用同_ingest_一樣嘅合理範圍(self):
        with tempfile.TemporaryDirectory() as d:
            records = [_pos(0xABC123, 35.0, 139.0, alt=32000, gs=8010),     # 800,000 ft、801 kt：當冇
                       _pos(0xABC123, 35.0, 139.0, alt=-123, gs=120)]       # 地面
            data = [(_ms(SLOT24) + 60000, records[:1]), (_ms(SLOT24) + 75000, records[1:])]
            globe_history.write_slot(DAY, 24, gzip.compress(heatmap_file(data), mtime=0), d)
            points = self._track(d, [])[0]['points']
            self.assertEqual([(p['alt'], p['gs']) for p in points], [(None, None), (None, 12.0)])
            self.assertEqual(points[0]['lat'], 35.0)                          # 座標照出


@override_settings(PLANE_HISTORY={'globe_history': {'track_source': 'fallback'}})
class TrackModeTests(SimpleTestCase):
    """未登入用唔用得鏡像：睇 `globe_history.public`，同 `track_source` 係兩個獨立開關。"""

    ANON = mock.Mock(user=mock.Mock(is_authenticated=False))
    OWNER = mock.Mock(user=mock.Mock(is_authenticated=True))

    def test_未登入而未公開一律_off_登入咗跟_config(self):
        self.assertEqual(tracks.track_mode(self.ANON), 'off')
        self.assertEqual(tracks.track_mode(self.OWNER), 'fallback')
        with override_settings(PLANE_HISTORY={'globe_history': {'public': True}}):
            self.assertEqual(tracks.track_mode(self.ANON), 'auto')
        with override_settings(PLANE_HISTORY={'globe_history': {'public': 'true'}}):    # 要真係 true
            self.assertEqual(tracks.track_mode(self.ANON), 'off')
        with override_settings(PLANE_HISTORY={}):
            self.assertEqual((tracks.track_mode(self.ANON), tracks.track_mode(self.OWNER)), ('off', 'auto'))

    def test_track_since_用得鏡像先講(self):
        with mock.patch.object(globe_history, 'first_day', return_value=date(2026, 4, 15)) as first_day:
            self.assertIsNone(tracks.track_since(self.ANON))
            self.assertIsNone(tracks.track_since_day(self.ANON))
            first_day.assert_not_called()                                   # 未登入連狀態檔都唔讀
            self.assertEqual(tracks.track_since(self.OWNER), '2026-04-15T00:00:00.000000+00:00')
            self.assertEqual(tracks.track_since_day(self.OWNER), '2026-04-15')
        with mock.patch.object(globe_history, 'first_day', return_value=None):          # 未有鏡像
            self.assertIsNone(tracks.track_since(self.OWNER))
            self.assertIsNone(tracks.track_since_day(self.OWNER))
        with override_settings(PLANE_HISTORY={'globe_history': {'track_source': 'off'}}), \
                mock.patch.object(globe_history, 'first_day', return_value=date(2026, 4, 15)):
            self.assertIsNone(tracks.track_since(self.OWNER))


class _Clock:
    """假時鐘：`sleep()` 淨係推前時間，唔會真係等。"""

    def __init__(self):
        self.now = 0.0
        self.slept = []

    def __call__(self):
        return self.now

    def sleep(self, seconds):
        self.slept.append(seconds)
        self.now += seconds


class _Receiver:
    """假接收機：`files[(day, slot)]` 係 body（回 200）、整數（回嗰個 status）或者 exception（raise）；冇就 404。"""

    def __init__(self, files=None, cost=0.0, clock=None):
        self.files = dict(files or {})
        self.calls = []
        self.cost, self.clock = cost, clock

    def __call__(self, day, slot):
        self.calls.append((day, slot))
        if self.clock is not None:
            self.clock.now += self.cost
        item = self.files.get((day, slot), 404)
        if isinstance(item, Exception):
            raise item
        if isinstance(item, int):
            return item, b'not found', {}
        return 200, item, {'content-encoding': 'gzip'}


def _cfg(**over):
    return {**globe_sync.mirror_settings({}), 'base_url': 'http://receiver.test/globe_history/',
            'start_date': DAY, **over}


NOW = datetime(2026, 12, 21, 13, 12, tzinfo=UTC)        # slot 25（12:30–13:00）啱啱過咗結算時間


class GlobeSyncPlanTests(SimpleTestCase):
    def _plan(self, now, start, state=None, root=None, **kw):
        with tempfile.TemporaryDirectory() as d:
            return list(globe_history.plan_slots(now, start, state or globe_history.empty_state(), root or d, **kw))

    def test_未過結算時間嘅_slot_唔會去攞(self):
        self.assertEqual(self._plan(NOW, DAY), [(DAY, s) for s in range(26)])
        self.assertEqual(self._plan(NOW - timedelta(minutes=3), DAY), [(DAY, s) for s in range(25)])
        self.assertEqual(self._plan(datetime(2026, 12, 21, 0, 39, tzinfo=UTC), DAY), [])
        self.assertEqual(self._plan(datetime(2026, 12, 21, 0, 40, tzinfo=UTC), DAY), [(DAY, 0)])

    def test_由新到舊_唔早過_start_date_跨日界(self):
        now = datetime(2026, 12, 22, 0, 10, tzinfo=UTC)     # 尋日 slot 47（23:30–00:00）啱啱結算
        plan = self._plan(now, date(2026, 12, 20))
        self.assertEqual(plan[:48], [(DAY, s) for s in range(48)])
        self.assertEqual(plan[48:], [(date(2026, 12, 20), s) for s in range(48)])
        self.assertEqual(self._plan(now, date(2026, 12, 23)), [])
        late = self._plan(datetime(2026, 12, 22, 0, 45, tzinfo=UTC), DAY)
        self.assertEqual(late[0], (date(2026, 12, 22), 0))  # 先攞今日啱啱出嘅，先到尋日

    def test_已有檔_absent_bad_都跳過(self):
        with tempfile.TemporaryDirectory() as d:
            for slot in range(20):
                globe_history.write_slot(DAY, slot, b'x', d)
            state = globe_history.empty_state()
            state['absent']['2026-12-21'] = [20, 21]
            state['bad']['2026-12-21'] = {'22': 'gzip 壞咗'}
            self.assertEqual(self._plan(NOW, DAY, state, d), [(DAY, 23), (DAY, 24), (DAY, 25)])
            self.assertEqual(self._plan(NOW, DAY, state, d, retry_bad=True), [(DAY, 22), (DAY, 23), (DAY, 24), (DAY, 25)])
            state['absent']['2026-12-21'] += [23, 24, 25]
            self.assertEqual(self._plan(NOW, DAY, state, d), [])                 # 齊晒：零請求


class GlobeSyncRunTests(SimpleTestCase):
    def _run(self, d, receiver, now=NOW, clock=None, **kw):
        clock = clock or _Clock()
        cfg = kw.pop('cfg', None) or _cfg()
        return globe_sync.sync(cfg, now=now, root=Path(d), fetch=receiver, sleep=clock.sleep, clock=clock, **kw)

    def test_200_原封不動落地_再跑零請求(self):
        files = {(DAY, s): slot_file(globe_history.slot_start(DAY, s)) for s in range(26)}
        with tempfile.TemporaryDirectory() as d:
            receiver = _Receiver(files)
            result = self._run(d, receiver)
            self.assertEqual((result['requests'], result['downloaded'], result['errors'], result['bad']), (26, 26, 0, 0))
            self.assertEqual(result['bytes'], sum(len(b) for b in files.values()))
            self.assertEqual((result['stopped'], result['aborted']), (None, None))
            self.assertEqual((result['first_day'], result['newest_end'], result['days'], result['files']),
                             ('2026-12-21', '2026-12-21T13:00:00+00:00', 1, 26))
            for (day, slot), body in files.items():
                self.assertEqual(globe_history.slot_path(day, slot, d).read_bytes(), body)
            state = globe_history.load_state(d)
            self.assertEqual(state['last_ok_at'], NOW.isoformat())
            self.assertEqual(state['last_run']['downloaded'], 26)
            self.assertEqual(globe_history.first_day(d), DAY)
            again = _Receiver(files)
            self.assertEqual(self._run(d, again)['requests'], 0)
            self.assertEqual(again.calls, [])

    def test_唔合格嘅檔唔落地_未夠舊下次再試_夠舊就記低(self):
        good = slot_file(SLOT24)
        files = {(DAY, 20): good[:-8],                                          # gzip 截斷
                 (DAY, 21): gzip.compress(b'x' * 17),                            # 唔係 16 嘅倍數
                 (DAY, 22): slot_file(SLOT24),                                   # 內容係另一個半小時
                 (DAY, 23): gzip.compress(RECORD.pack(1, 0, 0, 0, 0)),           # 冇時間片
                 (DAY, 24): good}
        cfg = _cfg()
        with tempfile.TemporaryDirectory() as d:
            for slot in range(20):
                globe_history.write_slot(DAY, slot, b'x', d)
            result = self._run(d, _Receiver(files), cfg=cfg)
            self.assertEqual((result['requests'], result['downloaded'], result['bad'], result['pending']), (6, 1, 4, 1))
            self.assertEqual(globe_history.have_slots(DAY, d), set(range(20)) | {24})
            self.assertEqual(globe_history.load_state(d)['bad'], {})            # 啱啱出嘅檔：下次再試
            self.assertEqual(self._run(d, _Receiver(files), cfg=cfg)['requests'], 5)
            later = NOW + timedelta(hours=48)                                   # 過咗 36 小時仲係咁：記低，唔再試
            cfg = _cfg(start_date=DAY)
            receiver = _Receiver(files)
            result = self._run(d, receiver, now=later, cfg=cfg, max_requests=0)
            self.assertEqual(sorted(globe_history.load_state(d)['bad']['2026-12-21']), ['20', '21', '22', '23'])
            self.assertEqual(globe_history.load_state(d)['bad']['2026-12-21']['20'], 'gzip 唔完整')
            self.assertEqual(result['bad'], 4)
            receiver = _Receiver(files)
            self._run(d, receiver, now=later, cfg=cfg, max_requests=0)
            self.assertFalse({(DAY, s) for s in (20, 21, 22, 23)} & set(receiver.calls))
            fixed = _Receiver({**files, (DAY, 20): slot_file(globe_history.slot_start(DAY, 20))})
            self._run(d, fixed, now=later, cfg=cfg, max_requests=0, retry_bad=True)
            self.assertIn(20, globe_history.have_slots(DAY, d))                  # --retry-bad：再試，得咗就由 bad 除名
            self.assertEqual(sorted(globe_history.load_state(d)['bad']['2026-12-21']), ['21', '22', '23'])

    def test_404_新嘅當未出_夠舊先記做冇(self):
        with tempfile.TemporaryDirectory() as d:
            result = self._run(d, _Receiver())
            self.assertEqual((result['requests'], result['pending'], result['absent'], result['errors']), (26, 26, 0, 0))
            self.assertEqual(globe_history.load_state(d)['absent'], {})
            self.assertEqual(self._run(d, _Receiver())['requests'], 26)          # 下次照問
            later = datetime(2026, 12, 23, 0, 10, tzinfo=UTC)
            result = self._run(d, _Receiver(), now=later, cfg=_cfg(start_date=date(2026, 12, 21)), max_requests=0)
            # 12-21 slot 0–22 已經完結超過 36 小時 → absent；其餘（12-21 尾、12-22 全日）仲係 pending
            self.assertEqual((result['absent'], result['pending']), (24, 72))
            self.assertEqual(globe_history.load_state(d)['absent'], {'2026-12-21': list(range(24))})
            receiver = _Receiver()
            self._run(d, receiver, now=later, cfg=_cfg(start_date=date(2026, 12, 21)), max_requests=0)
            self.assertEqual(len(receiver.calls), 72)                            # 記低咗嘅唔再問
            self.assertIsNone(self._run(d, _Receiver(), now=later)['first_day'])

    def test_max_requests_到就停_下次接住做(self):
        files = {(DAY, s): slot_file(globe_history.slot_start(DAY, s)) for s in range(26)}
        with tempfile.TemporaryDirectory() as d:
            first = self._run(d, _Receiver(files), max_requests=10)
            self.assertEqual((first['requests'], first['downloaded'], first['stopped']), (10, 10, 'max_requests'))
            second = self._run(d, _Receiver(files), cfg=_cfg(max_requests=10))
            self.assertEqual((second['requests'], second['stopped'], second['files']), (10, 'max_requests', 20))
            third = self._run(d, _Receiver(files), max_requests=10)
            self.assertEqual((third['requests'], third['stopped'], third['files']), (6, None, 26))

    def test_跑得太耐會停(self):
        files = {(DAY, s): slot_file(globe_history.slot_start(DAY, s)) for s in range(26)}
        with tempfile.TemporaryDirectory() as d:
            clock = _Clock()
            receiver = _Receiver(files, cost=400.0, clock=clock)                # 每個請求假扮用咗 400 秒
            result = self._run(d, receiver, clock=clock)
            self.assertEqual((result['stopped'], result['requests']), ('max_seconds', 5))

    def test_連續出錯就中止_訊息冇_host(self):
        boom = globe_sync.FetchError(globe_sync._error_kind(OSError(65, 'No route to host receiver.test')))
        with tempfile.TemporaryDirectory() as d:
            result = self._run(d, _Receiver({(DAY, s): boom for s in range(26)}))
            self.assertEqual((result['requests'], result['errors'], result['aborted']), (5, 5, 'OSError(65)'))
            self.assertNotIn('receiver.test', json.dumps(result))
            self.assertNotIn('last_ok_at', globe_history.load_state(d))
            self.assertEqual(globe_history.load_state(d)['last_run']['aborted'], 'OSError(65)')
            # 零星錯誤唔會中止：中間有成功就由頭數過
            files = {(DAY, s): slot_file(globe_history.slot_start(DAY, s)) for s in range(26)}
            for slot in (0, 1, 2, 3, 5, 6, 7, 8):
                files[(DAY, slot)] = 500 if slot % 2 else boom
            result = self._run(d, _Receiver(files))
            self.assertEqual((result['requests'], result['errors'], result['downloaded'], result['aborted']),
                             (26, 8, 18, None))
            self.assertNotIn('last_ok_at', globe_history.load_state(d))          # 有錯誤：唔當今次完全成功
            retry = _Receiver(files)                                             # 出錯嗰啲下次再試（今次連續 5 個，中止）
            result = self._run(d, retry)
            self.assertEqual((result['requests'], result['aborted']), (5, 'HTTP 500'))
            self.assertEqual(retry.calls, [(DAY, s) for s in (0, 1, 2, 3, 5)])

    def test_限速(self):
        files = {(DAY, s): slot_file(globe_history.slot_start(DAY, s)) for s in range(26)}
        with tempfile.TemporaryDirectory() as d:
            clock = _Clock()
            self._run(d, _Receiver(files), clock=clock, cfg=_cfg(rate_per_sec=2.0))
            self.assertEqual(len(clock.slept), 25)                               # 第一個請求唔使等
            self.assertAlmostEqual(sum(clock.slept), 25 / 2.0)
        with tempfile.TemporaryDirectory() as d:
            clock = _Clock()
            receiver = _Receiver(files, cost=0.2, clock=clock)                   # 請求本身用咗 0.2 秒：等少啲
            self._run(d, receiver, clock=clock, cfg=_cfg(rate_per_sec=2.0))
            self.assertAlmostEqual(sum(clock.slept), 25 * 0.3)
        with tempfile.TemporaryDirectory() as d:
            clock = _Clock()
            cfg = {**globe_sync.mirror_settings({'globe_history': {'rate_per_sec': 50}}),
                   'base_url': 'http://receiver.test/', 'start_date': DAY}
            self.assertEqual(cfg['rate_per_sec'], 5.0)                           # 硬上限
            self._run(d, _Receiver(files), clock=clock, cfg=cfg)
            self.assertAlmostEqual(sum(clock.slept), 25 / 5.0)

    def test_伺服器解壓咗或者壓多咗一層都頂得住(self):
        raw = heatmap_file([(_ms(SLOT24), [_pos(0xABC123, 35.0, 139.0)])])
        inner = gzip.compress(raw, mtime=0)
        with tempfile.TemporaryDirectory() as d:
            for slot in range(24):
                globe_history.write_slot(DAY, slot, b'x', d)
            self._run(d, _Receiver({(DAY, 24): raw}))                            # 冇壓縮嘅 body：自己壓返
            self.assertEqual(globe_history.read_slot(DAY, 24, d), raw)
            self.assertEqual(globe_history.slot_path(DAY, 24, d).read_bytes()[:2], b'\x1f\x8b')
        with tempfile.TemporaryDirectory() as d:
            for slot in range(24):
                globe_history.write_slot(DAY, slot, b'x', d)
            self._run(d, _Receiver({(DAY, 24): gzip.compress(inner)}))           # 壓咗兩層：拆走外面嗰層
            self.assertEqual(globe_history.slot_path(DAY, 24, d).read_bytes(), inner)

    def test_寫檔失敗向上拋_下次清走暫存檔(self):
        files = {(DAY, s): slot_file(globe_history.slot_start(DAY, s)) for s in range(26)}
        with tempfile.TemporaryDirectory() as d:
            with mock.patch.object(globe_history.os, 'replace', side_effect=OSError(28, 'No space left on device')), \
                    self.assertRaises(OSError):
                self._run(d, _Receiver(files))
            self.assertEqual(globe_history.have_slots(DAY, d), set())
            stray = globe_history.day_dir(DAY, d) / '.03-xyz.tmp'
            stray.write_bytes(b'half')
            self.assertEqual(self._run(d, _Receiver(files))['downloaded'], 26)
            self.assertFalse(stray.exists())

    def test_狀態檔壞咗當空_另一個_sync_行緊就_skip(self):
        files = {(DAY, s): slot_file(globe_history.slot_start(DAY, s)) for s in range(26)}
        with tempfile.TemporaryDirectory() as d:
            (Path(d) / globe_history.STATE_NAME).write_text('{broken', encoding='utf-8')
            self.assertEqual(self._run(d, _Receiver(files))['downloaded'], 26)
            with open(Path(d) / globe_history.LOCK_NAME, 'a+') as holder:
                fcntl.flock(holder, fcntl.LOCK_EX | fcntl.LOCK_NB)
                receiver = _Receiver(files)
                self.assertEqual(self._run(d, receiver), {'skipped': '另一個 sync 行緊'})
                self.assertEqual(receiver.calls, [])
            self.assertEqual(self._run(d, _Receiver(files))['requests'], 0)      # lock 放咗：照常

    def test_base_url_唔啱就中止_唔會亂連(self):
        with tempfile.TemporaryDirectory() as d:
            for bad in ('', 'ftp://receiver.test/x/', 'receiver.test/globe_history/', 'http://receiver.test:abc/'):
                result = globe_sync.sync(_cfg(base_url=bad), now=NOW, root=Path(d))
                self.assertEqual((result['aborted'], result['requests']), ('bad_base_url', 0), bad)


class GlobeSettingsTests(SimpleTestCase):
    def test_base_url_由_aircraft_json_url_推(self):
        derive = globe_sync.derive_base
        self.assertEqual(derive('http://receiver.test:8080/data/aircraft.json'), 'http://receiver.test:8080/globe_history/')
        self.assertEqual(derive('http://receiver.test/tar1090/data/aircraft.json'),
                         'http://receiver.test/tar1090/globe_history/')
        for odd in ('', None, 'http://receiver.test/aircraft.json', 'http://receiver.test/data/other.json'):
            self.assertEqual(derive(odd), '')
        cfg = globe_sync.mirror_settings({'source': {'aircraft_json_url': 'http://receiver.test:8080/data/aircraft.json'}})
        self.assertEqual(cfg['base_url'], 'http://receiver.test:8080/globe_history/')
        cfg = globe_sync.mirror_settings({'source': {'aircraft_json_url': 'http://receiver.test:8080/data/aircraft.json'},
                                          'globe_history': {'base_url': ' http://other.test/gh/ '}})
        self.assertEqual(cfg['base_url'], 'http://other.test/gh/')

    def test_預設值同夾範圍(self):
        cfg = globe_sync.mirror_settings({})
        self.assertEqual((cfg['enabled'], cfg['alert'], cfg['public'], cfg['track_source']), (False, False, False, 'auto'))
        self.assertEqual((cfg['rate_per_sec'], cfg['max_requests'], cfg['start_date'], cfg['base_url']),
                         (3.0, 3000, date(2026, 4, 1), ''))
        cfg = globe_sync.mirror_settings({'globe_history': {
            'enabled': True, 'alert': 'yes', 'public': 1, 'rate_per_sec': -1, 'max_requests': 'many',
            'start_date': '唔係日子', 'track_source': 'everything', 'unknown': 1}})
        self.assertEqual((cfg['enabled'], cfg['alert'], cfg['public']), (True, False, False))   # 要真係 true 先當開
        self.assertEqual((cfg['rate_per_sec'], cfg['max_requests'], cfg['start_date'], cfg['track_source']),
                         (3.0, 3000, date(2026, 4, 1), 'auto'))
        self.assertNotIn('unknown', cfg)
        cfg = globe_sync.mirror_settings({'globe_history': {'rate_per_sec': 1, 'max_requests': 0,
                                                            'start_date': '2026-01-01', 'track_source': 'fallback'}})
        self.assertEqual((cfg['rate_per_sec'], cfg['max_requests'], cfg['start_date'], cfg['track_source']),
                         (1.0, 0, date(2026, 1, 1), 'fallback'))

    def test_config_example_有齊呢個_block(self):
        from django.conf import settings
        example = json.loads((Path(settings.BASE_DIR) / 'src' / 'config.example.json').read_text(encoding='utf-8'))
        self.assertEqual(set(example['globe_history']), set(globe_sync.DEFAULTS))
        self.assertIs(example['globe_history']['enabled'], False)                # 新 clone 預設唔會自己去攞
        self.assertIs(example['globe_history']['public'], False)


class _Conn:
    """假 http.client 連線：照 script 逐個回應；記低開過幾多條連線。"""

    opened = []

    def __init__(self, host, port, timeout):
        self.script = _Conn.script
        _Conn.opened.append((host, port, timeout))
        self.requests = []
        self.closed = False

    def request(self, method, path, headers):
        self.requests.append((method, path, headers))
        _Conn.paths.append(path)
        item = self.script.pop(0)
        if isinstance(item, Exception):
            raise item
        self._response = item

    def getresponse(self):
        status, body, encoding = self._response
        resp = mock.Mock(status=status)
        resp.read.side_effect = lambda amt: body[:amt]
        resp.getheader.side_effect = lambda name: {'Content-Encoding': encoding}.get(name)
        return resp

    def close(self):
        self.closed = True


class GlobeFetcherTests(SimpleTestCase):
    def setUp(self):
        _Conn.opened, _Conn.paths, _Conn.script = [], [], []
        patcher = mock.patch.object(globe_sync.http.client, 'HTTPConnection', _Conn)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_路徑_keep_alive_同回應(self):
        _Conn.script = [(200, b'body-1', 'gzip'), (404, b'nope', None)]
        fetcher = globe_sync.Fetcher('http://receiver.test:8080/tar1090/globe_history')
        self.assertEqual(fetcher(DAY, 3), (200, b'body-1', {'content-encoding': 'gzip', 'content-type': ''}))
        self.assertEqual(fetcher(date(2026, 4, 5), 47)[0], 404)
        self.assertEqual(_Conn.paths, ['/tar1090/globe_history/2026/12/21/heatmap/03.bin.ttf',
                                       '/tar1090/globe_history/2026/04/05/heatmap/47.bin.ttf'])
        self.assertEqual(_Conn.opened, [('receiver.test', 8080, globe_sync.TIMEOUT)])    # 兩個請求用同一條連線
        fetcher.close()

    def test_舊連線俾對面閂咗會開新連線再試一次(self):
        _Conn.script = [(200, b'a', 'gzip'), ConnectionResetError(54, 'reset'), (200, b'b', 'gzip')]
        fetcher = globe_sync.Fetcher('http://receiver.test/globe_history/')
        self.assertEqual(fetcher(DAY, 0)[1], b'a')
        self.assertEqual(fetcher(DAY, 1)[1], b'b')
        self.assertEqual(len(_Conn.opened), 2)

    def test_新連線都失敗就報錯_訊息冇_host(self):
        _Conn.script = [OSError(65, 'No route to host: receiver.test')]
        fetcher = globe_sync.Fetcher('http://receiver.test/globe_history/')
        with self.assertRaises(globe_sync.FetchError) as ctx:
            fetcher(DAY, 0)
        self.assertEqual((ctx.exception.kind, str(ctx.exception)), ('OSError(65)', 'OSError(65)'))
        _Conn.script = [(200, b'a', 'gzip'), TimeoutError('timed out'), TimeoutError('timed out')]
        fetcher = globe_sync.Fetcher('http://receiver.test/globe_history/')
        fetcher(DAY, 0)
        with self.assertRaises(globe_sync.FetchError) as ctx:
            fetcher(DAY, 1)
        self.assertEqual(ctx.exception.kind, 'TimeoutError')
        self.assertEqual(len(_Conn.opened), 3)

    def test_太大嘅回應唔收(self):
        _Conn.script = [(200, b'x' * 40, 'gzip')]
        fetcher = globe_sync.Fetcher('http://receiver.test/globe_history/')
        with mock.patch.object(globe_sync, 'MAX_BODY', 32), self.assertRaises(globe_sync.FetchError) as ctx:
            fetcher(DAY, 0)
        self.assertEqual(ctx.exception.kind, 'too_large')


class GlobeProbeTests(SimpleTestCase):
    def test_probe_唔寫檔_報樣本同冇檔嘅_status(self):
        newest = globe_history.slot_of(NOW - globe_history.SETTLE - globe_history.SLOT)
        self.assertEqual(newest, (DAY, 25))
        yesterday = date(2026, 12, 20)
        receiver = _Receiver({
            newest: slot_file(globe_history.slot_start(*newest), slices=120),
            (yesterday, 0): slot_file(SLOT24),                                   # 內容唔屬於呢個 slot
        })
        with mock.patch.object(globe_history, 'write_slot', side_effect=AssertionError('probe 唔可以寫檔')):
            result = globe_sync.probe(_cfg(), now=NOW, fetch=receiver)
        self.assertEqual(receiver.calls, [newest, (yesterday, 0), (yesterday, 24), (date(2026, 12, 23), 47)])
        self.assertTrue(result['reachable'])
        self.assertEqual(result['missing_status'], 404)
        first, second, third = result['samples']
        self.assertEqual((first['slot'], first['status'], first['ok'], first['gzip']), ('2026-12-21/25', 200, True, True))
        self.assertEqual((first['index'], first['slices'], first['positions'], first['interval_ms']), (120, 120, 120, 15000))
        self.assertEqual((second['ok'], second['problem']), (False, '時間片唔屬於呢個半小時'))
        self.assertEqual((third['status'], 'ok' in third), (404, False))

    def test_連唔到(self):
        boom = globe_sync.FetchError('OSError(65)')
        result = globe_sync.probe(_cfg(), now=NOW, fetch=_Receiver({(DAY, 25): boom}))
        self.assertEqual((result['reachable'], result['error'], result['samples']), (False, 'OSError(65)', []))
        self.assertEqual(globe_sync.probe(_cfg(base_url=''), now=NOW)['error'], 'bad_base_url')


class _Cursor:
    def __init__(self, rows):
        self.rows, self.executed = rows, []

    def execute(self, sql, params):
        self.executed.append((sql, params))

    def fetchall(self):
        return self.rows


class SyncGlobeHistoryCommandTests(SimpleTestCase):
    RESULT = {'requests': 3, 'downloaded': 3, 'bytes': 100, 'absent': 0, 'pending': 0, 'errors': 0, 'bad': 0,
              'stopped': None, 'aborted': None, 'seconds': 1.0, 'first_day': '2026-12-21',
              'newest_end': '2026-12-21T13:00:00+00:00', 'days': 1, 'files': 3}
    SOURCE = {'source': {'aircraft_json_url': 'http://receiver.test:8080/data/aircraft.json'}}

    def _call(self, *args, plane_history=None, coverage=None, **patches):
        """行 command，回佢印出嚟嘅事件。覆蓋圖更新預設用假嘅（真嗰個會讀本機鏡像）。"""
        out = StringIO()
        self.coverage = coverage or mock.Mock(return_value={'added': 0, 'days': 0, 'seconds': 0.0})
        try:
            with self.settings(PLANE_HISTORY=plane_history if plane_history is not None else self.SOURCE), \
                    mock.patch.object(sync_command.coverage_history, 'update', self.coverage), \
                    mock.patch.multiple(sync_command.globe_sync, **patches):
                call_command('sync_globe_history', *args, stdout=out)
        finally:
            self.events = [json.loads(line) for line in out.getvalue().splitlines()]
        return self.events

    def test_未啟用就跳過_零請求(self):
        sync = mock.Mock()
        (event,) = self._call(sync=sync)
        self.assertEqual((event['event'], event['reason']), ('globe_history_skipped', 'globe_history.enabled 未開'))
        sync.assert_not_called()
        self.coverage.assert_not_called()

    def test_啟用咗或者_force_先抄_選項蓋過_config(self):
        sync = mock.Mock(return_value=dict(self.RESULT))
        enabled = {**self.SOURCE, 'globe_history': {'enabled': True}}
        event, coverage = self._call(plane_history=enabled, sync=sync)
        self.assertEqual((event['event'], event['downloaded'], event['files']), ('globe_history', 3, 3))
        self.assertEqual((coverage['event'], coverage['added']), ('coverage_history', 0))
        self.coverage.assert_called_once_with(enabled)
        self.assertIn('at', event)
        cfg = sync.call_args.args[0]
        self.assertEqual(cfg['base_url'], 'http://receiver.test:8080/globe_history/')
        self.assertEqual(sync.call_args.kwargs, {'max_requests': None, 'retry_bad': False})
        self._call('--force', '--base-url', 'http://127.0.0.1:8799/globe_history/', '--start-date', '2026-12-01',
                   '--rate', '99', '--max-requests', '50', '--retry-bad', sync=sync)
        cfg = sync.call_args.args[0]
        self.assertEqual((cfg['base_url'], cfg['start_date'], cfg['rate_per_sec']),
                         ('http://127.0.0.1:8799/globe_history/', date(2026, 12, 1), 5.0))
        self.assertEqual(sync.call_args.kwargs, {'max_requests': 50, 'retry_bad': True})

    def test_壞選項同砌唔到路徑(self):
        sync = mock.Mock()
        for args in (('--start-date', '21/12/2026'), ('--rate', '0'), ('--max-requests', '-1')):
            with self.assertRaises(CommandError):
                self._call('--force', *args, sync=sync)
        with self.assertRaises(CommandError) as ctx:
            self._call('--force', plane_history={}, sync=sync)
        self.assertIn('砌唔到', str(ctx.exception))
        sync.assert_not_called()

    def test_中止_全部出錯_寫唔到都回非零(self):
        aborted = {**self.RESULT, 'downloaded': 0, 'errors': 5, 'aborted': 'OSError(65)'}
        with self.assertRaises(CommandError) as ctx:
            self._call('--force', sync=mock.Mock(return_value=aborted))
        self.assertIn('OSError(65)', str(ctx.exception))
        with self.assertRaises(CommandError):
            self._call('--force', sync=mock.Mock(return_value={**self.RESULT, 'downloaded': 0, 'errors': 2}))
        # 零星錯誤（有檔攞到）下晚會再試：唔當失敗，淨係喺事件入面報數
        event, _coverage = self._call('--force', sync=mock.Mock(return_value={**self.RESULT, 'errors': 2}))
        self.assertEqual(event['errors'], 2)
        with self.assertRaises(CommandError) as ctx:
            self._call('--force', sync=mock.Mock(side_effect=OSError(28, 'No space left on device')))
        self.assertIn('寫鏡像失敗', str(ctx.exception))
        (event,) = self._call('--force', sync=mock.Mock(return_value={'skipped': '另一個 sync 行緊'}))
        self.assertEqual(event['event'], 'globe_history_skipped')

    def test_抄完更新覆蓋圖_no_sync_淨係做呢步(self):
        sync = mock.Mock(return_value=dict(self.RESULT))
        # --no-sync：唔掂接收機，未啟用都做得（淨係讀本機鏡像）
        (event,) = self._call('--no-sync', sync=sync,
                              coverage=mock.Mock(return_value={'added': 2, 'days': 9, 'seconds': 0.4}))
        self.assertEqual((event['event'], event['added'], event['days']), ('coverage_history', 2, 9))
        sync.assert_not_called()
        (event,) = self._call('--no-sync', sync=sync, coverage=mock.Mock(return_value={'skipped': '未設定'}))
        self.assertEqual(event['event'], 'coverage_history_skipped')
        with self.assertRaises(CommandError) as ctx:
            self._call('--no-sync', sync=sync, coverage=mock.Mock(side_effect=OSError(28, 'No space left')))
        self.assertIn('覆蓋圖', str(ctx.exception))
        self.assertEqual([e['event'] for e in self.events], ['coverage_history_failed'])
        sync.assert_not_called()
        # 抄到一半中止：之前齊咗嘅日子照入覆蓋圖，exit code 仲係講返中止
        aborted = {**self.RESULT, 'errors': 5, 'aborted': 'OSError(65)'}
        with self.assertRaises(CommandError) as ctx:
            self._call('--force', sync=mock.Mock(return_value=aborted))
        self.assertIn('OSError(65)', str(ctx.exception))
        self.assertEqual([e['event'] for e in self.events], ['globe_history', 'coverage_history'])
        # 抄得成但覆蓋圖寫唔到：鏡像事件照出，回非零
        with self.assertRaises(CommandError) as ctx:
            self._call('--force', sync=sync, coverage=mock.Mock(side_effect=OSError(28, 'No space left')))
        self.assertIn('覆蓋圖', str(ctx.exception))
        self.assertEqual([e['event'] for e in self.events], ['globe_history', 'coverage_history_failed'])
        # 另一個 sync 行緊（冇抄到嘢）：唔使計
        (event,) = self._call('--force', sync=mock.Mock(return_value={'skipped': '另一個 sync 行緊'}))
        self.coverage.assert_not_called()

    def test_probe_唔會_sync_連唔到回非零(self):
        sync = mock.Mock()
        probe = mock.Mock(return_value={'reachable': True, 'error': None, 'samples': [], 'missing_status': 404})
        (event,) = self._call('--probe', sync=sync, probe=probe)
        self.assertEqual((event['event'], event['missing_status']), ('globe_probe', 404))
        sync.assert_not_called()
        probe.return_value = {'reachable': False, 'error': 'OSError(65)', 'samples': [], 'missing_status': None}
        with self.assertRaises(CommandError) as ctx:
            self._call('--probe', sync=sync, probe=probe)
        self.assertIn('OSError(65)', str(ctx.exception))

    def test_compare_with_db_淨係數機同點(self):
        raw = heatmap_file([(_ms(SLOT24) + 15000 * i, [_pos(0xABC123, 35.0, 139.0), _pos(0x123456, 34.0, 138.0)])
                            for i in range(3)] + [(_ms(SLOT24) + 45000, [_pos(0x00000F, 33.0, 137.0, non_icao=True)])])
        cursor = _Cursor([('abc123', 2, 2), ('123456', 1, 0), ('fedcba', 4, 3)])
        result = sync_command.compare_with_db(raw, SLOT24, SLOT24 + timedelta(minutes=30), cursor)
        self.assertEqual(result, {
            'heatmap_points': 7, 'heatmap_aircraft': 3, 'db_rows': 7, 'db_aircraft': 3,
            'db_pos_rows': 5, 'db_pos_aircraft': 2, 'both': 1, 'heatmap_only': 2, 'db_only': 1, 'point_ratio': 1.4})
        sql, params = cursor.executed[0]
        self.assertEqual(params, ['2026-12-21T12:00:00.000000+00:00', '2026-12-21T12:30:00.000000+00:00'])
        self.assertNotIn('lat,', sql)                                            # 唔攞座標出嚟
        empty = sync_command.compare_with_db(raw, SLOT24, SLOT24 + timedelta(minutes=30), _Cursor([]))
        self.assertIsNone(empty['point_ratio'])

    def test_verify_db_讀鏡像同_DB_對(self):
        with tempfile.TemporaryDirectory() as d:
            globe_history.write_slot(DAY, 24, slot_file(SLOT24), d)
            db = mock.MagicMock()
            db.cursor.return_value.__enter__.return_value = _Cursor([('abc123', 1, 1)])
            out = StringIO()
            with mock.patch.object(sync_command.globe_history, 'MIRROR_DIR', Path(d)), \
                    mock.patch.object(sync_command, 'connection', db), self.settings(PLANE_HISTORY={}):
                call_command('sync_globe_history', '--verify-db', stdout=out)
                event = json.loads(out.getvalue())
                self.assertEqual((event['event'], event['slot'], event['both'], event['heatmap_points']),
                                 ('globe_verify', '2026-12-21/24', 1, 3))
                with self.assertRaises(CommandError) as ctx:
                    call_command('sync_globe_history', '--verify-db', '--slot', '2026-12-21T05:00', stdout=StringIO())
                self.assertIn('slot 10', str(ctx.exception))
                with self.assertRaises(CommandError):
                    call_command('sync_globe_history', '--verify-db', '--slot', 'noon', stdout=StringIO())

    def test_daily_maintenance_有呢步_失敗回非零_唔影響其他(self):
        from tracking.management.commands import daily_maintenance as maintenance_command
        out = StringIO()
        with mock.patch.object(maintenance_command, 'call_command') as inner:
            call_command('daily_maintenance', '--only', 'globe', stdout=out)
            inner.assert_called_once()
            self.assertEqual(inner.call_args.args, ('sync_globe_history',))
            with self.settings(PLANE_HISTORY={'mysql': {}, 'backup': {'dir': ''}}):
                call_command('daily_maintenance', '--only', 'backup', stdout=StringIO())
            inner.assert_called_once()                                           # 其他 --only 唔會去抄
        out = StringIO()
        with mock.patch.object(maintenance_command, 'call_command', side_effect=CommandError('連唔到')), \
                self.assertRaises(CommandError) as ctx:
            call_command('daily_maintenance', '--only', 'globe', stdout=out)
        self.assertIn('接收機歷史鏡像：連唔到', str(ctx.exception))
        self.assertEqual(json.loads(out.getvalue())['event'], 'globe_history_failed')
        # 真係行一次（未啟用）：經 daily_maintenance 出到 skipped 事件
        out = StringIO()
        with self.settings(PLANE_HISTORY={}):
            call_command('daily_maintenance', '--only', 'globe', stdout=out)
        self.assertEqual(json.loads(out.getvalue())['event'], 'globe_history_skipped')


class CoverageHistoryTests(SimpleTestCase):
    """全歷史覆蓋圖：逐日聚合、佐證規則、公開版唔掂真座標。"""

    RX = {'lat': 12.3412345, 'lon': 45.6787654}        # 亂作嘅座標（唔係日本）
    PUBLIC = (12.35, 45.70)                             # 化整到 0.05° 格
    T0 = datetime(2026, 12, 21, 3, 0, tzinfo=UTC)

    def _raw(self, tracks_):
        """`{icao: [(秒, lat, lon), …]}` → 一個 heatmap 檔（未壓縮）。"""
        by_time = {}
        for icao, points in tracks_.items():
            for second, lat, lon in points:
                by_time.setdefault(second, []).append(_pos(icao, lat, lon))
        return heatmap_file([(_ms(self.T0) + second * 1000, records) for second, records in sorted(by_time.items())])

    def _km(self, lat, lon, centre=None):
        return round(coverage_history.distance_bearing(*(centre or self.PUBLIC), lat, lon)[0], 1)

    def test_圓心_公開版化整_冇設定就冇(self):
        centres = coverage_history.centres({'receiver': self.RX})
        self.assertEqual(sorted(centres), ['exact', 'public'])
        self.assertAlmostEqual(centres['public'][0], 12.35)
        self.assertAlmostEqual(centres['public'][1], 45.70)
        self.assertEqual(centres['exact'], (12.3412345, 45.6787654))
        self.assertIsNone(coverage_history.centres({}))
        self.assertIsNone(coverage_history.centres({'receiver': {'lat': 12.3}}))

    def test_方位格同_SQL_同一條式(self):
        # queries.query_coverage：FLOOR(MOD(bearing + 371.25, 360) / 22.5)，0 = 正北居中
        for bearing, bucket in ((0, 0), (11.24, 0), (11.26, 1), (-11.24, 0), (-11.26, 15), (90, 4), (180, 8),
                                (-180, 8), (-90, 12), (348.74, 15), (348.76, 0), (359.9, 0)):
            self.assertEqual(coverage_history.bucket_of(bearing), bucket, bearing)

    def test_距離同方位(self):
        km, bearing = coverage_history.distance_bearing(12.0, 45.0, 13.0, 45.0)      # 正北一度
        self.assertAlmostEqual(km, 111.1947, places=3)                               # 同 ST_Distance_Sphere 一樣嘅半徑
        self.assertAlmostEqual(bearing, 0.0, places=6)
        self.assertAlmostEqual(abs(coverage_history.distance_bearing(12.0, 45.0, 11.0, 45.0)[1]), 180.0, places=6)
        self.assertAlmostEqual(coverage_history.distance_bearing(12.0, 45.0, 12.0, 46.0)[1], 90.0, delta=0.2)
        self.assertAlmostEqual(coverage_history.distance_bearing(12.0, 45.0, 12.0, 44.0)[1], -90.0, delta=0.2)

    def test_單獨一點唔計_要同一架機鄰點或者第二架機佐證(self):
        lat, lon = self.PUBLIC
        raw = self._raw({
            0xA00001: [(0, lat + 3.0, lon)],                                  # 北：單獨一點，冇人佐證
            0xA00002: [(0, lat + 1.0, lon), (15, lat + 1.002, lon)],          # 北：正常航跡
            0xA00003: [(0, lat, lon + 2.0)],                                  # 東：單獨一點
            0xA00004: [(30, lat, lon + 1.5)],                                 # 東：另一架機都去到呢度
            0xA00005: [(0, lat - 1.0, lon), (15, lat - 2.5, lon)],            # 南：15 秒跳 166 km
            0xA00006: [(0, lat, lon - 1.0), (135, lat, lon - 1.002)],         # 西：隔太耐
            0xA00007: [(0, lat + 3.9, lon), (15, lat + 3.902, lon)],          # 北：超過 400 km，成架唔計
        })
        got = coverage_history.aggregate_day([raw], {'public': self.PUBLIC})['public']
        self.assertEqual(sorted(got), ['km', 'km_raw', 'n'])
        self.assertEqual([got['n'][b] for b in (0, 4, 8, 12)], [3, 2, 2, 2])
        self.assertEqual(sum(got['n']), 9)
        self.assertEqual(got['km_raw'][0], self._km(lat + 3.0, lon))
        self.assertEqual(got['km'][0], self._km(lat + 1.002, lon))
        self.assertEqual(got['km_raw'][4], self._km(lat, lon + 2.0))
        self.assertEqual(got['km'][4], self._km(lat, lon + 1.5))             # 第二遠嗰架機
        self.assertEqual((got['km'][8], got['km_raw'][8]), (0.0, self._km(lat - 2.5, lon)))
        self.assertEqual((got['km'][12], got['km_raw'][12]), (0.0, self._km(lat, lon - 1.002)))
        self.assertLess(got['km_raw'][0], 400)

    def test_推算速度用最長可能嘅時間計(self):
        lat, lon = self.PUBLIC
        # 15 秒 9.3 km：照 15 秒計係 1,200 節（超標），但位置可以舊成一格，最長相隔 30 秒 = 600 節 → 收
        slow = self._raw({0xA00001: [(0, lat + 1.0, lon), (15, lat + 1.0833, lon)]})
        got = coverage_history.aggregate_day([slow], {'public': self.PUBLIC})['public']
        self.assertEqual(got['km'][0], self._km(lat + 1.0833, lon))
        # 15 秒 27.8 km：點計都超過 800 節 → 唔收
        fast = self._raw({0xA00001: [(0, lat + 1.0, lon), (15, lat + 1.25, lon)]})
        got = coverage_history.aggregate_day([fast], {'public': self.PUBLIC})['public']
        self.assertEqual((got['km'][0], got['km_raw'][0]), (0.0, self._km(lat + 1.25, lon)))

    def test_鄰點超出上限唔算佐證(self):
        lat, lon = self.PUBLIC
        # 399 km 同 400.3 km 兩點：去到上限嘅多數係雜訊，上限外嗰點唔可以幫上限內嗰點作證
        raw = self._raw({0xA00001: [(0, lat + 3.59, lon), (15, lat + 3.60, lon)]})
        got = coverage_history.aggregate_day([raw], {'public': self.PUBLIC})['public']
        self.assertEqual((got['n'][0], got['km'][0], got['km_raw'][0]), (1, 0.0, self._km(lat + 3.59, lon)))
        self.assertGreater(coverage_history.distance_bearing(lat, lon, lat + 3.60, lon)[0], 400)

    def test_跨檔都接得上_兩個圓心各自計(self):
        lat, lon = self.PUBLIC
        first = self._raw({0xA00001: [(0, lat + 1.0, lon)]})
        second = self._raw({0xA00001: [(15, lat + 1.002, lon)]})             # 下一個半小時檔嘅第一格
        exact = (self.RX['lat'], self.RX['lon'])
        got = coverage_history.aggregate_day([first, second], {'public': self.PUBLIC, 'exact': exact})
        self.assertEqual(got['public']['km'][0], self._km(lat + 1.002, lon))
        self.assertEqual(got['exact']['km'][0], self._km(lat + 1.002, lon, exact))
        self.assertNotEqual(got['public']['km'][0], got['exact']['km'][0])    # 呢個 test 分得出兩種計法
        # 公開版同真座標完全無關：換第二個真座標，公開版一個數都唔變
        other = coverage_history.aggregate_day([first, second], {'public': self.PUBLIC, 'exact': (20.0, 50.0)})
        self.assertEqual(other['public'], got['public'])
        self.assertEqual(coverage_history.aggregate_day([first, second], {'public': self.PUBLIC}),
                         {'public': got['public']})

    def _mirror_day(self, root, day, slots, complete=True):
        lat, lon = self.PUBLIC
        for slot in slots:
            start = globe_history.slot_start(day, slot)
            globe_history.write_slot(day, slot, slot_file(start, ((0xA00001, lat + 1.0, lon),)), root)
        if complete:
            state = globe_history.load_state(root)
            state['absent'][day.isoformat()] = [s for s in range(48) if s not in slots]
            globe_history.save_state(state, root)

    def test_update_淨係計齊咗嘅日子_計過唔再計(self):
        plane_history = {'receiver': self.RX}
        with tempfile.TemporaryDirectory() as d:
            root, path = Path(d) / 'mirror', Path(d) / 'out' / 'coverage-history.json'
            self.assertEqual(coverage_history.update({}, root, path), {'skipped': 'receiver.lat / receiver.lon 未設定'})
            self._mirror_day(root, DAY, (24, 25))
            self._mirror_day(root, DAY + timedelta(days=1), (0,), complete=False)        # 未齊：唔計
            result = coverage_history.update(plane_history, root, path)
            self.assertEqual((result['added'], result['days']), (1, 1))
            text = path.read_text(encoding='utf-8')
            history = json.loads(text)
            self.assertEqual((history['version'], history['max_km'], list(history['days'])), (1, 400, ['2026-12-21']))
            entry = history['days']['2026-12-21']
            self.assertEqual(sorted(entry), ['exact', 'f', 'public'])
            self.assertEqual((entry['f'], sum(entry['public']['n'])), (2, 6))
            self.assertEqual(len(entry['public']['km']), 16)
            for secret in ('"lat"', '"lon"', '12.34', '45.67', '12.35', '45.7'):     # 冇座標，連化整咗嗰個都冇
                self.assertNotIn(secret, text)
            stamp = path.stat().st_mtime_ns
            self.assertEqual(coverage_history.update(plane_history, root, path)['added'], 0)
            self.assertEqual(path.stat().st_mtime_ns, stamp)                              # 冇新嘢：唔重寫
            self._mirror_day(root, DAY + timedelta(days=1), (0,))                         # 第二日齊咗
            self.assertEqual(coverage_history.update(plane_history, root, path)['days'], 2)
            globe_history.write_slot(DAY, 30, slot_file(globe_history.slot_start(DAY, 30)), root)   # 之後補到一個檔
            result = coverage_history.update(plane_history, root, path)
            self.assertEqual((result['added'], result['days']), (1, 2))
            self.assertEqual(json.loads(path.read_text(encoding='utf-8'))['days']['2026-12-21']['f'], 3)
            path.write_text('{"version": 0, "days": {"2020-01-01": {}}}', encoding='utf-8')     # 舊版：由頭計
            result = coverage_history.update(plane_history, root, path)
            self.assertEqual((result['added'], result['days']), (2, 2))

    def _history(self, d, days, **over):
        path = Path(d) / 'coverage-history.json'
        path.write_text(json.dumps({'version': 1, 'max_km': 400, 'days': days, **over}), encoding='utf-8')
        return path

    def test_all_time_逐個方位取最大_同_30_日取大(self):
        def entry(first, second, n):
            block = {'n': [n] * 16, 'km': [first, second] + [0.0] * 14, 'km_raw': [0.0] * 16}
            return {'f': 48, 'public': block, 'exact': {**block, 'km': [first + 0.3, second + 0.3] + [0.0] * 14}}
        with tempfile.TemporaryDirectory() as d:
            path = self._history(d, {
                '2026-10-02': entry(50.2, 200.6, 2), '2026-10-01': entry(100.4, 30.1, 1),
                '2026-10-03': 'junk', '2026-10-04': {'public': {'n': [1], 'km': [999.0]}},      # 唔齊：當冇
                '2026-10-05': {'public': {'n': [1] * 16, 'km': ['999'] + [None] * 15}},          # 唔係數：當冇
            })
            public = coverage_history.all_time('public', path=path)
            self.assertEqual(public['buckets'], [100.0, 201.0] + [0.0] * 14)             # 公開版出整數
            self.assertEqual((public['samples'], public['max']), ([3] * 16, 201.0))
            self.assertEqual((public['since'], public['days'], public['approx']),
                             ('2026-10-01T00:00:00+00:00', 2, True))
            exact = coverage_history.all_time('exact', path=path)
            self.assertEqual((exact['buckets'][:2], exact['approx']), ([100.7, 200.9], False))
            # 同 30 日嗰個逐格取大：全歷史唔會細過 30 日
            recent = {'buckets': [150.0, 10.0, 33.0] + [0.0] * 13}
            merged = coverage_history.all_time('public', recent=recent, path=path)
            self.assertEqual((merged['buckets'][:3], merged['max']), ([150.0, 201.0, 33.0], 201.0))
            self.assertEqual(coverage_history.all_time('public', recent={'buckets': [500.0]}, path=path), public)
            self.assertEqual(coverage_history.all_time('public', recent={'buckets': None}, path=path), public)
            # 未有檔、版本唔啱、冇一日用得：一律 None（前端唔出個掣）
            self.assertIsNone(coverage_history.all_time('public', path=Path(d) / 'missing.json'))
            self.assertIsNone(coverage_history.all_time('public', path=self._history(d, {}, version=99)))
            self.assertIsNone(coverage_history.all_time('public', path=self._history(d, {'2026-10-03': 'junk'})))
            path.write_text('{broken', encoding='utf-8')
            self.assertIsNone(coverage_history.all_time('public', path=path))


class YearRangeMirrorTests(SimpleTestCase):
    """年度回顧嘅最遠距離：鏡像有嘅日子都計（存檔未有嘅月份淨係靠佢）。"""

    RX = {'lat': 12.3412345, 'lon': 45.6787654}
    CENTRE = (12.35, 45.70)

    @staticmethod
    def _slot(day, slot, tracks_, callsigns=()):
        """`{icao: [(秒, lon), …]}`（緯度同圓心一樣）→ 寫得入鏡像嘅 gzip。"""
        start = globe_history.slot_start(day, slot)
        by_time = {}
        for icao, points in tracks_.items():
            for second, lon in points:
                by_time.setdefault(second, []).append(_pos(icao, 12.35, lon))
        slices = [(_ms(start) + second * 1000, records) for second, records in sorted(by_time.items())]
        slices[-1][1].extend(_info(icao, text, 1200) for icao, text in callsigns)
        return gzip.compress(heatmap_file(slices), mtime=0)

    def _block(self, tmp, **kwargs):
        from tracking.services import year_review
        identity = lambda icao: {'icao': icao}      # noqa: E731
        with mock.patch.object(year_review, 'RANGE_CACHE_PATH', Path(tmp) / 'out' / 'range-cache.json'), \
                mock.patch.object(globe_history, 'MIRROR_DIR', Path(tmp) / 'mirror'), \
                self.settings(PLANE_HISTORY={'receiver': self.RX}):
            return year_review.range_block(2026, kwargs.pop('through', '2026-12-31'), identity,
                                           archive_dir=Path(tmp) / 'archive', **kwargs)

    def test_鏡像同存檔取遠嗰個_單獨一點照樣唔計(self):
        from tracking.services import year_review
        with tempfile.TemporaryDirectory() as tmp:
            mirror, archive = Path(tmp) / 'mirror', Path(tmp) / 'archive'
            archive.mkdir()
            with gzip.open(archive / 'sightings-2026-10-03.jsonl.gz', 'wt', encoding='utf-8') as fh:
                for seen_at, lon in (('2026-10-03T03:00:00.000000+00:00', 47.70), ('2026-10-03T03:00:30.000000+00:00', 47.73)):
                    fh.write(json.dumps({'id': 1, 'seen_at': seen_at, 'icao': 'aaa001', 'flight': 'ARC1 ',
                                         'lat': 12.35, 'lon': lon, 'raw_json': '{}'}) + '\n')
            # 同一日鏡像去得更遠；另外有一粒單獨嘅遠點（冇佐證）
            globe_history.write_slot(date(2026, 10, 3), 6, self._slot(date(2026, 10, 3), 6, {
                0xAAA002: [(0, 48.20), (15, 48.203)], 0xCCC002: [(0, 49.00)]}, [(0xAAA002, 'MIR1', )]), mirror)
            # 存檔未有嘅月份：得鏡像有
            globe_history.write_slot(date(2026, 6, 10), 0, self._slot(date(2026, 6, 10), 0, {
                0xBBB002: [(0, 46.50), (15, 46.503)]}), mirror)
            with mock.patch.object(year_review, 'iter_mirror_positions',
                                   wraps=year_review.iter_mirror_positions) as reader:
                block = self._block(tmp)
                self.assertEqual(reader.call_count, 2)
                self.assertEqual(self._block(tmp), block)
                self.assertEqual(reader.call_count, 2)                       # 冇變：唔使再讀
                globe_history.write_slot(date(2026, 6, 10), 1, self._slot(date(2026, 6, 10), 1, {
                    0xBBB002: [(0, 46.60), (15, 46.603)]}), mirror)
                grown = self._block(tmp)
                self.assertEqual(reader.call_count, 3)                       # 淨係重讀多咗檔嗰日
            cache_text = (Path(tmp) / 'out' / 'range-cache.json').read_text(encoding='utf-8')
        far = year_review._haversine_km(12.35, 45.70, 12.35, 48.203)
        self.assertEqual(block['farthest'], {'icao': 'aaa002', 'flight': 'MIR1', 'date': '2026-10-03', 'km': round(far)})
        self.assertEqual(block['coverage'], {'from': '2026-06-10', 'to': '2026-10-03', 'days': 2})
        self.assertEqual(block['monthly'], [
            {'month': '2026-06', 'km': round(year_review._haversine_km(12.35, 45.70, 12.35, 46.503))},
            {'month': '2026-10', 'km': round(far)}])
        self.assertEqual(grown['monthly'][0]['km'], round(year_review._haversine_km(12.35, 45.70, 12.35, 46.603)))
        for secret in ('"lat"', '"lon"', '12.34', '45.67'):
            self.assertNotIn(secret, cache_text)

    def test_冇鏡像就同以前一樣(self):
        with tempfile.TemporaryDirectory() as tmp:
            (Path(tmp) / 'archive').mkdir()
            self.assertEqual(self._block(tmp), {'available': False, 'reason': 'no_points'})


class GlobeMirrorAlertTests(SimpleTestCase):
    """`healthcheck_alert` 嘅鏡像落後 check：enabled 同 alert 都開咗先查。"""

    NOW = datetime(2026, 12, 24, 12, 0, tzinfo=UTC)
    ON = {'globe_history': {'enabled': True, 'alert': True}}

    def _state(self, d, newest_end):
        state = globe_history.empty_state()
        state['newest_end'] = newest_end.isoformat() if newest_end else None
        globe_history.save_state(state, d)

    def test_未開就唔查(self):
        with tempfile.TemporaryDirectory() as d:
            for cfg in ({}, {'globe_history': {'enabled': True}}, {'globe_history': {'alert': True}}):
                self.assertIsNone(healthcheck_alert._globe_problem(cfg, self.NOW, d))

    def test_落後超過兩晚先報(self):
        with tempfile.TemporaryDirectory() as d:
            self.assertIn('未有任何檔', healthcheck_alert._globe_problem(self.ON, self.NOW, d))
            self._state(d, self.NOW - timedelta(hours=49))
            self.assertIsNone(healthcheck_alert._globe_problem(self.ON, self.NOW, d))
            self._state(d, self.NOW - timedelta(hours=51))
            problem = healthcheck_alert._globe_problem(self.ON, self.NOW, d)
            self.assertIn('落後 51 小時', problem)
            self.assertIn('2026-12-22 09:00 UTC', problem)
            self._state(d, None)
            self.assertIn('未有任何檔', healthcheck_alert._globe_problem(self.ON, self.NOW, d))

    def test_同一單事故_24_小時先再_push(self):
        command = healthcheck_alert.Command(stdout=StringIO())
        state, now_t = {}, self.NOW.timestamp()
        with mock.patch.object(healthcheck_alert, '_send', return_value=200) as send:
            command._flag_alert(state, 'globe', '接收機歷史鏡像落後 51 小時', now_t, healthcheck_alert.GLOBE_DEDUP_HOURS)
            command._flag_alert(state, 'globe', '接收機歷史鏡像落後 52 小時', now_t + 3600, healthcheck_alert.GLOBE_DEDUP_HOURS)
            self.assertEqual(send.call_count, 1)
            command._flag_alert(state, 'globe', None, now_t + 7200, healthcheck_alert.GLOBE_DEDUP_HOURS)
            self.assertEqual(state, {})
