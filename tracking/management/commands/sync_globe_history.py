"""manage.py sync_globe_history — 將接收機嘅 heatmap 歷史抄落 `data/globe_history/`。

接收機（readsb）每半小時寫一個 heatmap 檔（每 15 秒一次位置），由 2026-04-15 起都喺度，
但淨係喺接收機嗰部機有一份。呢個 command 將佢哋原封不動抄落本機，之後舊 pass 嘅航跡、
全歷史覆蓋圖、分析都由本機鏡像讀。每晚由 `daily_maintenance` 帶住跑（`--only globe`）。

抄完順手將新齊嘅日子計入全歷史覆蓋圖（`data/coverage-history.json`，睇 coverage_history.py）；
`--no-sync` 淨係做呢步，唔掂網絡。

輸出 JSON lines，冇接收機嘅 host 同座標。詳情睇 tracking/services/globe_sync.py、globe_history.py。
"""

import json
from datetime import date, datetime, timezone

from django.conf import settings
from django.core.management.base import BaseCommand, CommandError
from django.db import DatabaseError, connection

from src import raw_archive
from tracking.services import coverage_history, globe_heatmap, globe_history, globe_sync


def compare_with_db(raw, start, end, cursor):
    """一個 slot 嘅 heatmap 位置同 `sightings_raw` 同一個半小時對數（淨係數機同點，唔出座標）。"""
    heat = {}
    for row in globe_heatmap.positions(raw):
        icao = globe_heatmap.icao_str(row[1])
        heat[icao] = heat.get(icao, 0) + 1
    # seen_at 係 utf8mb4_unicode_ci 字串：界線一定要帶 6 位微秒（睇 raw_archive.iso_bound）
    cursor.execute(
        """SELECT icao, COUNT(*) AS n, SUM(lat IS NOT NULL AND lon IS NOT NULL) AS pos
           FROM sightings_raw WHERE seen_at >= %s AND seen_at < %s GROUP BY icao""",
        [raw_archive.iso_bound(start), raw_archive.iso_bound(end)])
    db_rows = db_pos_rows = 0
    db_all, db_pos = set(), set()
    for icao, n, pos in cursor.fetchall():
        db_rows += int(n)
        db_all.add(icao)
        if pos:
            db_pos_rows += int(pos)
            db_pos.add(icao)
    heat_points = sum(heat.values())
    return {
        'heatmap_points': heat_points, 'heatmap_aircraft': len(heat),
        'db_rows': db_rows, 'db_aircraft': len(db_all),
        'db_pos_rows': db_pos_rows, 'db_pos_aircraft': len(db_pos),
        'both': len(db_pos & heat.keys()), 'heatmap_only': len(heat.keys() - db_pos),
        'db_only': len(db_pos - heat.keys()),
        'point_ratio': round(heat_points / db_pos_rows, 2) if db_pos_rows else None,
    }


class Command(BaseCommand):
    help = ('將接收機 globe_history 嘅 heatmap 檔（每 15 秒一次位置）抄落 data/globe_history/；'
            '可以中斷再續，已經抄咗嘅唔會再攞。')

    def add_arguments(self, parser):
        parser.add_argument('--probe', action='store_true',
                            help='唯讀檢查接收機嘅檔啱唔啱預期，唔寫任何檔')
        parser.add_argument('--verify-db', action='store_true',
                            help='將鏡像入面一個 slot 同 sightings_raw 同一個半小時對數（唔掂網絡）')
        parser.add_argument('--slot', help='--verify-db 用：UTC 時間，例如 2026-12-21T12:00（預設鏡像最新嗰個）')
        parser.add_argument('--base-url', help='蓋過 config（例如 dev 用本機假接收機）')
        parser.add_argument('--start-date', help='向後補到邊日為止（YYYY-MM-DD），蓋過 config')
        parser.add_argument('--rate', type=float, help='每秒幾多個請求，蓋過 config（硬上限 5）')
        parser.add_argument('--max-requests', type=int, help='今次最多幾多個請求（0 = 唔限），蓋過 config')
        parser.add_argument('--force', action='store_true', help='globe_history.enabled 未開都照做')
        parser.add_argument('--retry-bad', action='store_true', help='再試之前唔合格嘅 slot')
        parser.add_argument('--no-sync', action='store_true',
                            help='唔去接收機攞檔，淨係由本機鏡像更新全歷史覆蓋圖（唔掂網絡）')

    def handle(self, *args, **opts):
        cfg = self._settings(opts)
        if opts['probe']:
            return self._probe(cfg)
        if opts['verify_db']:
            return self._verify(opts['slot'])
        if opts['no_sync']:
            if not self._coverage():
                raise CommandError('全歷史覆蓋圖更新失敗（睇上面嘅 coverage_history_failed）')
            return None
        if not (cfg['enabled'] or opts['force']):
            self._emit('globe_history_skipped', {'reason': 'globe_history.enabled 未開'})
            return None
        if not cfg['base_url']:
            raise CommandError('砌唔到接收機 globe_history 路徑：填 globe_history.base_url，'
                               '或者 source.aircraft_json_url 要係 …/data/aircraft.json')
        try:
            result = globe_sync.sync(cfg, max_requests=opts['max_requests'], retry_bad=opts['retry_bad'])
        except OSError as e:
            raise CommandError(f'寫鏡像失敗：{type(e).__name__}（{e.strerror or "?"}）') from None
        if 'skipped' in result:
            self._emit('globe_history_skipped', {'reason': result['skipped']})
            return None
        self._emit('globe_history', result)
        # 抄到幾多計幾多：就算今次中途斷咗，之前齊咗嘅日子都照入覆蓋圖
        coverage_ok = self._coverage()
        if result['aborted']:
            raise CommandError(f'連續 {globe_sync.MAX_CONSECUTIVE_ERRORS} 次攞唔到，中止（{result["aborted"]}）')
        if result['errors'] and not result['downloaded']:
            raise CommandError(f'{result["errors"]} 個請求出錯，一個檔都攞唔到')
        if not coverage_ok:
            raise CommandError('全歷史覆蓋圖更新失敗（睇上面嘅 coverage_history_failed）')
        return None

    def _coverage(self):
        """將鏡像入面新齊嘅日子計入全歷史覆蓋圖；成功（包括冇嘢要做）回 True。"""
        try:
            result = coverage_history.update(settings.PLANE_HISTORY)
        except (OSError, ValueError) as e:
            self._emit('coverage_history_failed', {'error': f'{type(e).__name__}: {e}'})
            return False
        self._emit('coverage_history_skipped' if 'skipped' in result else 'coverage_history', result)
        return True

    def _settings(self, opts):
        cfg = globe_sync.mirror_settings(settings.PLANE_HISTORY)
        if opts['base_url']:
            cfg['base_url'] = opts['base_url']
        if opts['start_date']:
            try:
                cfg['start_date'] = date.fromisoformat(opts['start_date'])
            except ValueError:
                raise CommandError('--start-date 要係 YYYY-MM-DD') from None
        if opts['rate'] is not None:
            if opts['rate'] <= 0:
                raise CommandError('--rate 要大過 0')
            cfg['rate_per_sec'] = min(opts['rate'], globe_sync.MAX_RATE)
        if opts['max_requests'] is not None and opts['max_requests'] < 0:
            raise CommandError('--max-requests 唔可以係負數')
        return cfg

    def _probe(self, cfg):
        if not cfg['base_url']:
            raise CommandError('砌唔到接收機 globe_history 路徑')
        result = globe_sync.probe(cfg)
        self._emit('globe_probe', result)
        if not result['reachable']:
            raise CommandError(f'連唔到接收機（{result["error"]}）')

    def _verify(self, slot_arg):
        if slot_arg:
            try:
                when = datetime.fromisoformat(slot_arg)
            except ValueError:
                raise CommandError('--slot 要係 UTC 時間，例如 2026-12-21T12:00') from None
            when = when.replace(tzinfo=timezone.utc) if when.tzinfo is None else when
        else:
            newest_end = globe_history.mirror_extent()[1]
            if newest_end is None:
                raise CommandError('鏡像未有任何檔')
            when = newest_end - globe_history.SLOT
        day, slot = globe_history.slot_of(when)
        try:
            raw = globe_history.read_slot(day, slot)
        except globe_heatmap.HeatmapFormatError as e:
            raise CommandError(f'鏡像呢個 slot 壞咗：{e}') from None
        if raw is None:
            raise CommandError(f'鏡像冇 {day.isoformat()} slot {slot:02d}')
        start = globe_history.slot_start(day, slot)
        try:
            with connection.cursor() as cursor:
                result = compare_with_db(raw, start, start + globe_history.SLOT, cursor)
        except DatabaseError as e:
            raise CommandError(f'讀唔到 sightings_raw：{type(e).__name__}') from None
        self._emit('globe_verify', {'slot': f'{day.isoformat()}/{slot:02d}', **result})

    def _emit(self, event, payload):
        self.stdout.write(json.dumps({'event': event, **payload,
                                      'at': datetime.now(timezone.utc).isoformat()},
                                     ensure_ascii=False))
