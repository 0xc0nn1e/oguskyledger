"""manage.py daily_maintenance — data/ log rotation + MySQL 備份。

launchd `com.connie.plane-history.maintenance` 每日 04:30 跑一次。兩樣各自獨立：
rotation 失敗照做備份，任何一樣失敗 command 都回非 0（launchd last exit code 睇得到）。
`backup.dir` 未設定就印 `backup_skipped` 跳過，唔當失敗。輸出 JSON lines，詳情睇
tracking/services/maintenance.py。
"""

import json
from datetime import datetime, timezone

from django.conf import settings
from django.core.management.base import BaseCommand, CommandError

from tracking.services import maintenance


class Command(BaseCommand):
    help = '每日維護：data/ log rotation，同埋 MySQL 備份去 backup.dir（未設定就跳過）。'

    def add_arguments(self, parser):
        parser.add_argument('--only', choices=('rotate', 'backup'), help='淨係做其中一樣')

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
                self._emit('backup_failed', {'error': str(e)})
                errors.append(f'備份：{e}')
        if errors:
            raise CommandError('；'.join(errors))

    def _emit(self, event, payload):
        self.stdout.write(json.dumps({'event': event, **payload,
                                      'at': datetime.now(timezone.utc).isoformat()},
                                     ensure_ascii=False))
