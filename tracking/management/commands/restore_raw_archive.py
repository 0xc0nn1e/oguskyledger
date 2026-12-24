"""manage.py restore_raw_archive — 將 data/raw-archive/ 嘅日檔讀返入 sightings_raw。

由備份還原 DB 之後用（主 dump 唔包 sightings_raw）。預設淨係預覽：列出每日會點做，`--apply` 先寫。
規則同限制睇 tracking/services/raw_restore.py。輸出 JSON lines，最後一行係總結。
"""

import argparse
import json
from datetime import date, datetime, timezone

from django.core.management.base import BaseCommand, CommandError
from django.db import DatabaseError, IntegrityError, connection, transaction

from tracking.services import raw_restore


def _day(text):
    try:
        return date.fromisoformat(text)
    except ValueError as e:
        raise argparse.ArgumentTypeError(f'日子要寫 YYYY-MM-DD：{text}') from e


class Command(BaseCommand):
    help = ('將 data/raw-archive/ 嘅日檔讀返入 sightings_raw：淨係補 MySQL 一行都冇嘅日子。'
            '預設淨係預覽，--apply 先寫。')

    def add_arguments(self, parser):
        parser.add_argument('--from', dest='first', type=_day,
                            help='由邊個 UTC 日開始（YYYY-MM-DD）；預設係保留期（30 日）入面最舊嗰日')
        parser.add_argument('--to', dest='last', type=_day,
                            help='到邊個 UTC 日為止；預設係最新嗰個存檔')
        parser.add_argument('--apply', action='store_true', help='真係寫入（預設淨係預覽）')
        parser.add_argument('--new-ids', action='store_true',
                            help='唔用存檔入面嘅 id，由 MySQL 派新嘅（原本嘅 id 俾人用咗先要）')
        parser.add_argument('--include-expired', action='store_true',
                            help='連過咗保留期嘅日子都寫；pipeline 嘅 prune 下一轉會刪返，淨係臨時分析先用')

    def handle(self, *args, first=None, last=None, apply=False, new_ids=False, include_expired=False,
               **opts):
        now = datetime.now(timezone.utc)
        days = raw_restore.default_range(now)
        if first or last:
            if not days and not (first and last):
                raise CommandError('未有 raw 存檔；要指定日子就 --from 同 --to 都要寫')
            first = first or days[0]
            last = last or days[-1]
            if first > last:
                raise CommandError(f'--from（{first}）遲過 --to（{last}）')
            days = raw_restore.day_range(first, last)
        if not days:
            raise CommandError('未有 raw 存檔（data/raw-archive/ 係空嘅）')

        summary = {'event': 'summary', 'applied': apply, 'days': len(days), 'restored_days': 0,
                   'restored_rows': 0, 'to_restore': 0, 'has_rows': 0, 'expired': 0, 'no_file': 0}
        try:
            with connection.cursor() as cursor:
                for item in raw_restore.plan(cursor, days, now, include_expired=include_expired):
                    action = item['action']
                    if action != 'restore':
                        summary[action] += 1
                    elif not apply:
                        summary['to_restore'] += 1
                    else:
                        item['rows'] = self._restore(cursor, date.fromisoformat(item['day']), new_ids)
                        summary['restored_days'] += 1
                        summary['restored_rows'] += item['rows']
                    self._emit(item)
        except DatabaseError as e:
            raise CommandError(f'DB 出錯：{e}') from e
        self._emit(summary)
        if not apply and summary['to_restore']:
            self.stderr.write(f'預覽：有 {summary["to_restore"]} 日可以寫入，加 --apply 先會寫。')

    def _restore(self, cursor, day, new_ids):
        try:
            with transaction.atomic():
                return raw_restore.restore_day(cursor, day, new_ids=new_ids)
        except IntegrityError as e:
            raise CommandError(f'{day} 冇寫入：存檔入面嘅 id 撞咗 MySQL 現有嘅 row。'
                               f'加 --new-ids 由 MySQL 派新 id。（{e}）') from e
        except raw_restore.RestoreError as e:
            raise CommandError(f'{day} 冇寫入：{e}') from e

    def _emit(self, payload):
        self.stdout.write(json.dumps(payload, ensure_ascii=False))
