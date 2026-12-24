"""manage.py unlock_login — 清走登入失敗計數，即刻解鎖（見 web/login_throttle.py）。

自己打錯太多次，或者外面有人撞到鎖咗，又唔想等時間窗完，就喺呢部機行一次。
"""

import json
from datetime import datetime, timezone

from django.core.cache import caches
from django.core.management.base import BaseCommand

from web.login_throttle import CACHE_ALIAS


class Command(BaseCommand):
    help = '清走登入失敗計數（即刻解除登入鎖）。'

    def handle(self, *args, **opts):
        caches[CACHE_ALIAS].clear()
        self.stdout.write(json.dumps(
            {'event': 'login_unlocked', 'at': datetime.now(timezone.utc).isoformat()},
            ensure_ascii=False))
