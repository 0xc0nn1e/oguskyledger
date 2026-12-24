"""manage.py restore_drill — 還原演習：將備份還原入一個用完即棄嘅 MySQL container 再驗。

唔會掂現有嘅 DB。做法同驗啲乜睇 tracking/services/restore_drill.py。結果印出嚟（JSON），
同一份寫入 `data/restore-drill.json`（未開始就停咗嗰啲唔寫，例如搵唔到備份檔）；有問題 command
回非 0。而家嘅資料量大約半分鐘，期間會食多少少 CPU 同記憶體（演習 container 限咗 768 MB、一個 CPU）。
"""

import contextlib
import json
import signal
from pathlib import Path

from django.conf import settings
from django.core.management.base import BaseCommand, CommandError
from django.db import DatabaseError, connection

from tracking.services import restore_drill


def _stop(signum, frame):
    raise SystemExit(128 + signum)


@contextlib.contextmanager
def _cleanup_on_signals():
    """SIGTERM / SIGHUP（熄 terminal）預設係即刻死，唔行清理：改做 SystemExit，等演習 container 刪得切。"""
    previous = {}
    try:
        for sig in (signal.SIGTERM, signal.SIGHUP):
            previous[sig] = signal.signal(sig, _stop)
    except ValueError:   # 唔喺 main thread（例如俾其他 code call_command）：冇得裝，照做
        pass
    try:
        yield
    finally:
        for sig, handler in previous.items():
            signal.signal(sig, handler)


class Command(BaseCommand):
    help = ('還原演習：開一個臨時 MySQL container，將備份灌入去再驗，驗完即刪；唔掂現有嘅 DB。'
            '冇畀 --dump 就用 backup.dir 最新嗰份；冇就即場由現有 DB dump 一份嚟試。')

    def add_arguments(self, parser):
        parser.add_argument('--dump', help='要試嘅備份檔（.sql.gz）：呢個 project 嘅主 dump，或者其他 mysqldump 出嘅成個 DB')
        parser.add_argument('--tail', help='同主 dump 一對嘅 raw tail（…raw-tail.sql.gz）；備份本身包埋 sightings_raw 就唔使')
        parser.add_argument('--raw-days', type=int, default=restore_drill.RAW_DAYS,
                            help=f'驗 raw 存檔最新嗰幾多日（預設 {restore_drill.RAW_DAYS}，0 = 唔驗）')

    def handle(self, *args, dump=None, tail=None, raw_days=restore_drill.RAW_DAYS, **opts):
        if tail and not dump:
            raise CommandError('--tail 要同 --dump 一齊用')
        if raw_days < 0:
            raise CommandError('--raw-days 唔可以係負數')
        try:
            live_tables = connection.introspection.table_names()
        except DatabaseError as e:
            raise CommandError(f'讀唔到現有 DB 嘅表清單：{e}') from e
        with _cleanup_on_signals():
            record = restore_drill.run_drill(
                settings.PLANE_HISTORY, live_tables,
                Path(settings.BASE_DIR) / 'data' / restore_drill.RECORD_NAME,
                dump=dump, tail=tail, raw_days=raw_days)
        self.stdout.write(json.dumps(record, ensure_ascii=False, indent=1))
        if not record['ok']:
            what = '還原演習做唔到（未開始，上次嘅結果照留）' if record.get('not_run') else '還原演習失敗'
            raise CommandError(f'{what}：' + '；'.join(record['problems']))
