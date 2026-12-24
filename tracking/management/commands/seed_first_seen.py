"""由舊資料起好 first_seen 表（「第一次見」push 嘅歷史）。

    manage.py seed_first_seen            # 淨係預覽：會加幾多行
    manage.py seed_first_seen --apply    # 寫入

可以重複跑：只補表入面未有嘅（kind, value），已經有嘅唔郁。補嘅行 status = history。
"""

from collections import Counter

from django.core.management.base import BaseCommand

from tracking.models import FirstSeen
from tracking.services import first_seen


class Command(BaseCommand):
    help = '由 aircraft_passes／registry 起好 first_seen 表（預設淨係預覽，--apply 先寫）。'

    def add_arguments(self, parser):
        parser.add_argument('--apply', action='store_true', help='真係寫入（預設淨係預覽）')

    def handle(self, *args, apply=False, **options):
        existing = set(FirstSeen.objects.values_list('kind', 'value'))
        missing = [r for r in first_seen.history_rows() if (r[0], r[1]) not in existing]
        counts = Counter(r[0] for r in missing)
        summary = '、'.join(f'{label} {counts.get(kind, 0)}' for kind, label in FirstSeen.KINDS)
        self.stdout.write(f'表入面已有 {len(existing)} 行；未有：{summary}')
        if not apply:
            self.stdout.write('預覽完（冇寫入）。加 --apply 先寫。')
            return
        FirstSeen.objects.bulk_create(
            [FirstSeen(kind=kind, value=value, icao=icao, flight=flight, seen_at=when, status=FirstSeen.HISTORY)
             for kind, value, icao, flight, when in missing],
            batch_size=500, ignore_conflicts=True)
        self.stdout.write(self.style.SUCCESS(f'已加 {len(missing)} 行。'))
