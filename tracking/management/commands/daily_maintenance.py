"""manage.py daily_maintenance — data/ log rotation + MySQL 備份 + VRS 航線更新 + 接收機歷史鏡像 + 年度回顧。

launchd `com.connie.plane-history.maintenance` 每日 04:30 跑一次。五樣各自獨立：
一樣失敗照做其餘，任何一樣失敗 command 都回非 0（launchd last exit code 睇得到）。
`backup.dir` 未設定就印 `backup_skipped` 跳過，唔當失敗；`globe_history.enabled` 未開同樣只印
`globe_history_skipped`。輸出 JSON lines，詳情睇 tracking/services/maintenance.py、
tracking/services/route_import.py、tracking/services/globe_sync.py 同 tracking/services/year_review.py。
"""

import json
from datetime import datetime, timezone

from django.conf import settings
from django.core.management import call_command
from django.core.management.base import BaseCommand, CommandError
from django.db import DatabaseError

from tracking.services import maintenance, operator_import, route_import, year_review


class Command(BaseCommand):
    help = ('每日維護：data/ log rotation、MySQL 備份去 backup.dir（未設定就跳過）、'
            '由 VRS standing-data 更新 callsign_routes 同 callsign_operators、'
            '抄接收機 heatmap 歷史落 data/globe_history/（未啟用就跳過）、重算年度回顧。')

    def add_arguments(self, parser):
        parser.add_argument('--only', choices=('rotate', 'backup', 'vrs', 'globe', 'year'), help='淨係做其中一樣')

    def handle(self, *args, only=None, **opts):
        errors = []
        if only in (None, 'rotate'):
            try:
                result = maintenance.rotate_logs(settings.BASE_DIR / 'data',
                                                 web_pid=maintenance.web_master_pid())
                self._emit('rotate', result)
            except OSError as e:
                self._emit('rotate_failed', {'error': str(e)})
                errors.append(f'log rotation：{e}')
        if only in (None, 'backup'):
            try:
                result = maintenance.run_backup(settings.PLANE_HISTORY)
                self._emit('backup_skipped' if 'skipped' in result else 'backup', result)
            except maintenance.BackupError as e:
                # 做成咗嘅部分（例如 raw 存檔照樣抄咗）一齊記低
                self._emit('backup_failed', {'error': str(e), **getattr(e, 'result', {})})
                errors.append(f'備份：{e}')
        if only in (None, 'vrs'):
            # build_passes 只重算最近 3 日，所以每日更新唔會改到舊 pass：舊 pass 保留當時嘅航線
            try:
                result, _ = route_import.import_routes()
                self._emit('vrs_routes', result)
            except (route_import.RouteImportError, DatabaseError) as e:
                self._emit('vrs_routes_failed', {'error': str(e)})
                errors.append(f'VRS 航線：{e}')
            # 航空公司名（callsign_operators）用同一個 clone；航線失敗都照試，clone 多數仲喺度
            try:
                result, _ = operator_import.import_operators()
                self._emit('vrs_operators', result)
            except (route_import.RouteImportError, DatabaseError) as e:
                self._emit('vrs_operators_failed', {'error': str(e)})
                errors.append(f'VRS 航空公司：{e}')
        if only in (None, 'globe'):
            # 排喺備份同 VRS 後面：補歷史嗰幾晚要跑十幾分鐘，唔好阻住佢哋
            try:
                call_command('sync_globe_history', stdout=self.stdout)
            except CommandError as e:
                self._emit('globe_history_failed', {'error': str(e)})
                errors.append(f'接收機歷史鏡像：{e}')
        if only in (None, 'year'):
            # 排最後：航空公司名啱啱更新完、接收機歷史啱啱抄完先計
            try:
                for result in year_review.refresh_due_years():
                    self._emit('year_review', result)
            except (DatabaseError, OSError, ValueError) as e:
                self._emit('year_review_failed', {'error': str(e)})
                errors.append(f'年度回顧：{e}')
        if errors:
            raise CommandError('；'.join(errors))

    def _emit(self, event, payload):
        self.stdout.write(json.dumps({'event': event, **payload,
                                      'at': datetime.now(timezone.utc).isoformat()},
                                     ensure_ascii=False))
