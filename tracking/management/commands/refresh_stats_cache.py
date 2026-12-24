"""預先計算 `/stats/` 需要嘅兩組 API payload，同埋首頁嘅每日稀客排行。"""

from django.core.management.base import BaseCommand, CommandError
from django.db import DatabaseError

from tracking.services import rare_ranking
from tracking.services.stats_cache import CACHE_PATH, refresh_stats_cache


class Command(BaseCommand):
    help = '重新計算 /api/stats、/api/discover 同 /api/rare，原子寫入持久 cache。'

    def add_arguments(self, parser):
        parser.add_argument('--only', choices=('stats', 'rare'), help='淨係做其中一樣')

    def handle(self, *args, only=None, **options):
        # 兩樣各自獨立：一樣失敗唔好阻住另一樣更新，做晒先報錯畀 launchd
        stats_error = rare_error = None
        if only in (None, 'stats'):
            try:
                snapshot = refresh_stats_cache()
                self.stdout.write(self.style.SUCCESS(
                    f"統計 cache 已更新：{CACHE_PATH}（{snapshot['duration_seconds']:.3f}s）"
                ))
            except Exception as e:
                stats_error = e
        if only in (None, 'rare'):
            try:
                snapshot = rare_ranking.refresh_rare_ranking()
                self.stdout.write(self.style.SUCCESS(
                    f"稀客排行已更新：{rare_ranking.CACHE_PATH}（{snapshot['duration_seconds']:.3f}s）"
                ))
            except (DatabaseError, OSError) as e:
                rare_error = e
        if stats_error is not None:
            raise stats_error
        if rare_error is not None:
            raise CommandError(f'稀客排行：{rare_error}')
