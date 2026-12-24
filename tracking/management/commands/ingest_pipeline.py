"""manage.py ingest_pipeline — sequential pipeline，跟舊 run_ingest.sh 嘅 order。

launchd 用 StartInterval=60 trigger。Build_passes 永遠跑喺 ingest 之後，
避免 race condition（兩個 60s plist 唔保證 order）。

Step：
1. ingest.py --once          — 抓 tar1090（raw 先 commit）+ push rule 通知
2. gap_fill.py               — 由接收機嘅歷史快照補返 ingest 斷咗嗰幾分鐘（容錯；config gap_fill.mode）
3. enrich_registry.py        — 新機入 registry（VRS 有就即刻有登記／機型）
4. backfill_reg_browser.py   — quick browser reg backfill（容錯，rc 非零繼續）
5. enrich_operator.py        — operator by flight prefix / callsign_operators
6. build_passes.py           — 20 min gap aggregate
7. archive_raw.py            — 已完結嘅 UTC 日 raw 存檔做 gzip JSONL（容錯）
8. prune_raw.py              — retention，清舊 sightings_raw（容錯；唔會刪未存檔嘅日子）

跑完再做三個即時提示（各自獨立，出錯唔影響 pipeline）：
- 緊急 squawk（7500 / 7600 / 7700）push（tracking/services/squawk_alert.py）
- 「第一次見」push：新機型／新航空公司／新註冊號（tracking/services/first_seen.py）
- 直升機群集事故 push（query_live 即時快照 → detect → cooldown dedup → push）
"""

import sys
import time
from datetime import datetime, timedelta, timezone

from django.conf import settings
from django.core.management.base import BaseCommand, CommandError
from django.db import connection

from tracking.models import FirstSeen
from tracking.services import first_seen, squawk_alert
from tracking.services.queries import query_live
from tracking.services.runner import run_script

PIPELINE = [
    ('ingest.py', ['--once'], 30, False),                  # script, args, timeout, lenient
    # 容錯：由接收機嘅歷史快照補返斷咗嗰幾分鐘（config gap_fill.mode，預設關）。要喺 build_passes 同
    # archive_raw 之前：補咗嘅 raw 同一輪入 pass、入存檔。
    ('gap_fill.py', None, 45, True),
    ('enrich_registry.py', None, 60, False),
    ('backfill_reg_browser.py', None, 180, True),          # 容錯
    ('enrich_operator.py', None, 60, False),
    ('build_passes.py', None, 120, False),
    ('archive_raw.py', None, 120, True),                   # 容錯：存檔失敗唔 stop pipeline，prune 會自己避開未存檔嘅日子
    ('prune_raw.py', None, 60, True),                      # 容錯：retention，prune 舊 sightings_raw，失敗唔 stop pipeline
]

HELI_LABEL = 'HELI-CLUSTER'   # push_log label，同時做 cluster push 嘅 dedup key
HELI_RETRY_MINUTES = 5        # 群集 / 緊急 squawk push 送唔到，隔幾耐先再試
ALERT_PUSH_TIMEOUT = 8        # 即時提示 push 嘅 timeout（秒）：launchd 60 秒就起下一輪，唔好拖


def _now_stamp():
    return datetime.now(timezone.utc).isoformat(timespec='seconds')


def heli_cooling(last_ok_at, last_failed_at, now, cooldown_min):
    """群集 push 而家應唔應該收住。

    送到嘅 push 先起 cooldown；送唔到嘅只係隔 HELI_RETRY_MINUTES 再試。以前失敗都當數，
    push server 啱啱喺事故嗰陣壞咗就成個 cooldown 都唔會再通知。
    pushed_at 格式怪就當冇嗰筆紀錄，照 push。
    """
    for pushed_at, minutes in ((last_ok_at, cooldown_min),
                               (last_failed_at, min(HELI_RETRY_MINUTES, cooldown_min))):
        if not pushed_at:
            continue
        try:
            age = now - datetime.fromisoformat(pushed_at)
        except (ValueError, TypeError):
            continue
        if age < timedelta(minutes=minutes):
            return True
    return False


class Command(BaseCommand):
    help = '跑成個 60 秒 pipeline：ingest → enrich → build_passes（sequential）+ 緊急 squawk / 第一次見 / 直升機群集 push。'

    def handle(self, *args, **opts):
        try:
            self._run_pipeline()
        finally:
            # 即時提示獨立於 pass；必要步驟嘅失敗仍要交返畀 launchd。
            self._emergency_squawk_push()
            self._first_seen_push()
            self._heli_cluster_push()

    def _run_pipeline(self):
        for script, script_args, timeout, lenient in PIPELINE:
            start = time.monotonic()
            try:
                r = run_script(script, script_args, timeout=timeout)
            except Exception as e:
                self.stderr.write(self.style.ERROR(f'[{_now_stamp()}] {script} crashed: {e!r}'))
                if not lenient:
                    raise CommandError(f'{script} 執行失敗') from e
                continue
            duration = time.monotonic() - start
            if r.returncode != 0:
                tag = 'WARNING' if lenient else 'ERROR'
                fn = self.style.WARNING if lenient else self.style.ERROR
                # 個 step 自己嘅 traceback 冇時間戳，呢行緊貼喺佢後面
                self.stderr.write(fn(f'[{_now_stamp()}] {tag} {script} rc={r.returncode} duration={duration:.1f}s'))
                if not lenient:
                    raise CommandError(f'{script} 執行失敗（結束碼 {r.returncode}）')

    def _emergency_squawk_push(self):
        """緊急 squawk → push（規則睇 tracking/services/squawk_alert.py）。

        任何例外都吞咗、淨係出 warning，唔好搞冧 pipeline。
        """
        try:
            from web.models import SiteConfig
            if not SiteConfig.load().squawk_alert_enabled:
                return
            secret = (settings.PLANE_HISTORY.get('push') or {}).get('secret')
            if not secret:
                return
            now = datetime.now(timezone.utc)
            alerts = squawk_alert.pick_alerts(squawk_alert.recent_rows(now), now)
            if not alerts:
                return

            src_dir = str(settings.BASE_DIR / 'src')
            if src_dir not in sys.path:
                sys.path.insert(0, src_dir)
            from notifier import send_push

            for alert in alerts:
                label = squawk_alert.LABEL_PREFIX + alert['code']
                # dedup 同直升機群集一樣靠 push_log：送到先起 cooldown，送唔到隔一陣再試
                last = {}
                with connection.cursor() as cur:
                    for ok in (1, 0):
                        cur.execute(
                            "SELECT pushed_at FROM push_log WHERE label = %s AND icao = %s AND ok = %s "
                            "ORDER BY id DESC LIMIT 1",
                            [label, alert['icao'], ok],
                        )
                        row = cur.fetchone()
                        last[ok] = row[0] if row else None
                if heli_cooling(last[1], last[0], now, squawk_alert.COOLDOWN_MINUTES):
                    continue

                registration, aircraft_type, route = squawk_alert.aircraft_details(
                    alert['icao'], alert['flight'])
                msg = squawk_alert.message(alert, registration, aircraft_type, route)
                status = send_push(secret, msg, timeout=ALERT_PUSH_TIMEOUT)
                with connection.cursor() as cur:
                    cur.execute(
                        "INSERT INTO push_log (pushed_at, icao, callsign, registration, label, route, http_status, ok) "
                        "VALUES (%s, %s, %s, %s, %s, %s, %s, %s)",
                        [datetime.now(timezone.utc).isoformat(), alert['icao'], alert['flight'],
                         registration, label, route, status,
                         1 if (status and 200 <= status < 300) else 0],
                    )
                self.stdout.write(f"squawk push：{alert['icao']} {alert['code']} status={status}")
        except Exception as e:
            self.stderr.write(self.style.WARNING(f'emergency_squawk_push 出錯（唔影響 pipeline）: {e!r}'))

    def _first_seen_push(self):
        """「第一次見」→ push（規則睇 tracking/services/first_seen.py）。

        開關淨係管 push；偵測同記錄一定做。任何例外都吞咗、淨係出 warning。
        """
        try:
            from web.models import SiteConfig
            cfg = SiteConfig.load()
            toggles = {FirstSeen.TYPE: cfg.first_seen_type_enabled,
                       FirstSeen.AIRLINE: cfg.first_seen_airline_enabled,
                       FirstSeen.AIRFRAME: cfg.first_seen_airframe_enabled}
            secret = (settings.PLANE_HISTORY.get('push') or {}).get('secret')
            send = None
            if secret:
                src_dir = str(settings.BASE_DIR / 'src')
                if src_dir not in sys.path:
                    sys.path.insert(0, src_dir)
                from notifier import send_push

                def send(msg):
                    return send_push(secret, msg, timeout=ALERT_PUSH_TIMEOUT)

            for icao, kinds, outcome in first_seen.run(datetime.now(timezone.utc), toggles, send):
                self.stdout.write(f"first seen：{icao} {'+'.join(kinds)} {outcome}")
        except Exception as e:
            self.stderr.write(self.style.WARNING(f'first_seen_push 出錯（唔影響 pipeline）: {e!r}'))

    def _heli_cluster_push(self):
        """直升機群集 → push（cooldown 內 dedup，借 push_log，零新表）。

        任何例外都吞咗、淨係出 warning，唔好搞冧 pipeline。
        """
        try:
            from web.models import SiteConfig
            cfg = SiteConfig.load()
            secret = (settings.PLANE_HISTORY.get('push') or {}).get('secret')
            if not secret:
                return
            # query_live 已經按 SiteConfig 計好 heli_cluster（含 radius_km）；disabled 會回 active=False。
            hc = query_live().get('heli_cluster') or {}
            if not hc.get('active'):
                return
            # dedup：cooldown 分鐘內已經送到過 HELI-CLUSTER 就唔再 push（見 heli_cooling）。
            # （interval job 每 cycle 都係 fresh process，所以一定要靠 DB 持久 dedup，唔可以用記憶體。）
            last = {}
            with connection.cursor() as cur:
                for ok in (1, 0):
                    cur.execute(
                        "SELECT pushed_at FROM push_log WHERE label = %s AND ok = %s ORDER BY id DESC LIMIT 1",
                        [HELI_LABEL, ok],
                    )
                    row = cur.fetchone()
                    last[ok] = row[0] if row else None
            if heli_cooling(last[1], last[0], datetime.now(timezone.utc), cfg.heli_cluster_cooldown_min):
                return  # 仲喺 cooldown（或者啱啱先試過送唔到），skip

            n = hc.get('count')
            center = hc.get('center') or [0.0, 0.0]
            lat, lon = float(center[0]), float(center[1])
            msg = f'⚠ {n} 架直升機喺 ({lat:.2f}, {lon:.2f}) 附近聚集 — 可能有事故'

            # notifier 純 subprocess（openssl + curl），無 DB import，唔會撞 runner 講嗰個 PyMySQL 問題。
            src_dir = str(settings.BASE_DIR / 'src')
            if src_dir not in sys.path:
                sys.path.insert(0, src_dir)
            from notifier import send_push
            status = send_push(secret, msg)

            with connection.cursor() as cur:
                cur.execute(
                    "INSERT INTO push_log (pushed_at, icao, callsign, registration, label, route, http_status, ok) "
                    "VALUES (%s, %s, %s, %s, %s, %s, %s, %s)",
                    [datetime.now(timezone.utc).isoformat(), None, f'{n}機', None, HELI_LABEL,
                     f'{lat:.2f},{lon:.2f}', status, 1 if (status and 200 <= status < 300) else 0],
                )
            self.stdout.write(f'heli cluster push：{n} 機 @ ({lat:.2f},{lon:.2f}) status={status}')
        except Exception as e:
            self.stderr.write(self.style.WARNING(f'heli_cluster_push 出錯（唔影響 pipeline）: {e!r}'))
