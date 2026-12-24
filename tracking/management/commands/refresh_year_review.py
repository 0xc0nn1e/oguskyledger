"""manage.py refresh_year_review — 計年度回顧（/year/<年>/ 用嘅 JSON）。

平時由 `daily_maintenance` 每日行；補完資料（例如補返航空公司名或者位置歷史）之後想即刻重算就手動行，
已經定稿嘅年份要加 `--force`。詳情睇 tracking/services/year_review.py。
"""

import json

from django.core.management.base import BaseCommand, CommandError
from django.db import DatabaseError

from tracking.services import year_review


class Command(BaseCommand):
    help = '計年度回顧，寫入 data/year-review/<年>.json。'

    def add_arguments(self, parser):
        parser.add_argument('--year', type=int, help='淨係計呢一年（預設：由資料最早嗰年計到今年）')
        parser.add_argument('--force', action='store_true', help='已經定稿嘅年份都重算')
        parser.add_argument('--archive-dir', help='raw 存檔目錄（預設 data/raw-archive）')

    def handle(self, *args, year=None, force=False, archive_dir=None, **opts):
        try:
            if year is None:
                results = year_review.refresh_due_years(force=force, archive_dir=archive_dir)
            else:
                results = [year_review.refresh_year(year, force=force, archive_dir=archive_dir)]
        except (DatabaseError, OSError, ValueError) as e:
            raise CommandError(f'年度回顧：{e}') from e
        for result in results:
            self.stdout.write(json.dumps(result, ensure_ascii=False))
