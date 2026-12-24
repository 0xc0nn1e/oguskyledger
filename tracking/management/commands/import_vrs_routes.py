"""manage.py import_vrs_routes — 由 VRS standing-data 重建 callsign_routes 同 callsign_operators。

  import_vrs_routes                              # git 攞最新 VRS，重建 callsign_routes + callsign_operators
  import_vrs_routes --no-fetch                   # 用現有 clone，唔上網
  import_vrs_routes --backfill-passes            # 順手將 VRS 有航線嘅舊 pass 改用 VRS（改之前記低原值）
  import_vrs_routes --backfill-operators         # 順手補冇航空公司名嘅舊 pass（改之前記低原值）
  import_vrs_routes --backfill-operators --dry-run  # 淨係數會改幾多，乜都唔寫

daily_maintenance 每日 04:30 會做第一種。詳情睇 tracking/services/route_import.py 同 operator_import.py。
"""

import json
from datetime import datetime, timezone

from django.core.management.base import BaseCommand, CommandError
from django.db import DatabaseError

from tracking.services import operator_import, route_import


class Command(BaseCommand):
    help = ('由 VRS standing-data 重建 callsign_routes 同 callsign_operators；'
            '--backfill-passes / --backfill-operators 順手補舊 pass。')

    def add_arguments(self, parser):
        parser.add_argument('--no-fetch', action='store_true', help='唔 git fetch，用現有 clone')
        parser.add_argument('--backfill-passes', action='store_true',
                            help='VRS 有合理航線嘅舊 pass 改用 VRS（改之前記低原值）')
        parser.add_argument('--backfill-operators', action='store_true',
                            help='冇航空公司名嘅舊 pass 用 callsign 補（改之前記低原值）')
        parser.add_argument('--dry-run', action='store_true',
                            help='淨係計，唔寫 callsign_routes、callsign_operators 同 aircraft_passes')

    def handle(self, *args, no_fetch=False, backfill_passes=False, backfill_operators=False,
               dry_run=False, **opts):
        try:
            result, route_map = route_import.import_routes(do_fetch=not no_fetch, dry_run=dry_run)
            self._emit('vrs_routes', result)
            if backfill_passes:
                self._emit('vrs_backfill', route_import.backfill_passes(route_map, dry_run=dry_run))
            result, table = operator_import.import_operators(dry_run=dry_run)
            self._emit('vrs_operators', result)
            if backfill_operators:
                self._emit('operator_backfill',
                           operator_import.backfill_pass_operators(table, set(route_map), dry_run=dry_run))
        except (route_import.RouteImportError, DatabaseError) as e:
            raise CommandError(f'VRS 資料：{e}') from e

    def _emit(self, event, payload):
        self.stdout.write(json.dumps({'event': event, **payload,
                                      'at': datetime.now(timezone.utc).isoformat()},
                                     ensure_ascii=False))
