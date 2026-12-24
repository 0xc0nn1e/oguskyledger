"""manage.py normalise_countries — 將 DB 入面嘅國家名統一做中文。

  normalise_countries           # 淨係預覽：會改幾多行、邊個值改做邊個值，乜都唔寫
  normalise_countries --apply   # 真係改（改之前將原值寫入 data/country-fix-<時間>.jsonl.gz）

掂 aircraft_registry_cache.country 同 aircraft_passes.country。日常寫入（enrich_registry、
browser_bulk_backfill）已經出中文，呢個指令係執返舊資料，或者由舊備份還原之後再行一次。
規則睇 tracking/services/country_fix.py 同 src/country_names.py。
"""

import json
from datetime import datetime, timezone

from django.core.management.base import BaseCommand, CommandError
from django.db import DatabaseError

from tracking.services import country_fix
from tracking.services.route_import import RouteImportError


class Command(BaseCommand):
    help = '將 aircraft_registry_cache 同 aircraft_passes 嘅國家名統一做中文（預設淨係預覽）。'

    def add_arguments(self, parser):
        parser.add_argument('--apply', action='store_true',
                            help='真係寫入 DB（唔加就淨係預覽）；改之前記低原值')

    def handle(self, *args, apply=False, **opts):
        try:
            result = country_fix.normalise(apply=apply)
        except (RouteImportError, DatabaseError, OSError) as e:
            raise CommandError(f'國家名：{e}') from e
        self.stdout.write(json.dumps({'event': 'country_fix', **result,
                                      'at': datetime.now(timezone.utc).isoformat()},
                                     ensure_ascii=False))
