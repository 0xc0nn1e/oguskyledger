"""Tracking models — sightings / passes / route snapshots。

設計重點：
- `db_table` 對返舊 table 名（`sightings_raw` / `aircraft_passes` / `aircraft_route_snapshots`），
  唔 wipe ~50 日歷史資料。
- `seen_at` / `first_seen` / `last_seen` / `observed_at` 暫保留 `CharField(max_length=40)`
  兼容舊 ISO string（UTC `+00:00` 同 JST `+09:00` 都會出現）。第二期 migration
  再 ALTER 做 DateTimeField，今期唔做避免大規模 backfill。
- ORM filter 用 `__gte` / `__lte` 對住 `.isoformat()` 嘅 string；ISO 8601 lexicographic
  compare 同 chronological 一致（前提：時區一致），所以暫時 work。
"""

from django.db import models


class Sighting(models.Model):
    """`sightings_raw`：每次抓 tar1090 寫入一條 row。"""

    seen_at = models.CharField(max_length=40, db_index=True)
    receiver_name = models.CharField(max_length=128)
    source_name = models.CharField(max_length=128)
    icao = models.CharField(max_length=16, db_index=True)
    flight = models.CharField(max_length=32, blank=True, null=True)
    category = models.CharField(max_length=16, blank=True, null=True)
    alt_baro = models.FloatField(blank=True, null=True)
    alt_geom = models.FloatField(blank=True, null=True)
    gs = models.FloatField(blank=True, null=True)
    track = models.FloatField(blank=True, null=True)
    lat = models.FloatField(blank=True, null=True)
    lon = models.FloatField(blank=True, null=True)
    # `raw_json` 係 LONGTEXT，唔係 MySQL native JSON，所以用 TextField 而唔係 JSONField，
    # 避免 `__contains` lookup 行錯
    raw_json = models.TextField()

    class Meta:
        db_table = 'sightings_raw'
        indexes = [
            models.Index(fields=['icao', 'seen_at'], name='idx_sightings_icao_seen_at'),
        ]

    def __str__(self):
        return f'{self.icao}@{self.seen_at}'


class Pass(models.Model):
    """`aircraft_passes`：每 20 分鐘 gap 聚合一個 pass。"""

    pass_id = models.BigAutoField(primary_key=True)
    pass_date = models.CharField(max_length=16, db_index=True)  # 'YYYY-MM-DD' (JST)
    icao = models.CharField(max_length=16, db_index=True)
    flight = models.CharField(max_length=32, blank=True, null=True)
    operator = models.CharField(max_length=255, blank=True, null=True)
    country = models.CharField(max_length=64, blank=True, null=True)
    category = models.CharField(max_length=16, blank=True, null=True)
    first_seen = models.CharField(max_length=40)
    last_seen = models.CharField(max_length=40)
    samples = models.IntegerField()
    min_alt_baro = models.FloatField(blank=True, null=True)
    max_alt_baro = models.FloatField(blank=True, null=True)
    min_gs = models.FloatField(blank=True, null=True)
    max_gs = models.FloatField(blank=True, null=True)
    from_airport = models.CharField(max_length=64, blank=True, null=True)
    to_airport = models.CharField(max_length=64, blank=True, null=True)

    class Meta:
        db_table = 'aircraft_passes'
        indexes = [
            models.Index(fields=['icao', 'pass_date'], name='idx_passes_icao_date'),
            # 用最新 pass 定補算起點，再按時間窗揀已有紀錄。
            models.Index(fields=['last_seen'], name='idx_passes_last_seen'),
        ]

    def __str__(self):
        return f'{self.icao} {self.pass_date} ({self.flight or "—"})'


class RouteSnapshot(models.Model):
    """`aircraft_route_snapshots`：每次 FR24 攞到 from/to + ADS-B callsign 時記低。"""

    snapshot_id = models.AutoField(primary_key=True)
    icao = models.CharField(max_length=16)
    flight = models.CharField(max_length=32)
    from_airport = models.CharField(max_length=64, blank=True, null=True)
    to_airport = models.CharField(max_length=64, blank=True, null=True)
    observed_at = models.CharField(max_length=40)

    class Meta:
        db_table = 'aircraft_route_snapshots'
        indexes = [
            models.Index(fields=['icao', 'flight', 'observed_at'], name='idx_snap_icao_flight'),
        ]

    def __str__(self):
        return f'{self.icao}/{self.flight} {self.from_airport}>{self.to_airport}'


class CallsignRoute(models.Model):
    """`callsign_routes`：callsign → 航線，由 VRS standing-data 每日重建（`import_vrs_routes`）。

    `build_passes` 用佢填 pass 嘅 from/to（優先過 FR24 snapshot）。只存離接收機 400 km
    內嘅航線；多段航線揀最近接收機嗰段。詳情睇 `src/vrs_routes.py`。
    """

    callsign = models.CharField(max_length=16, primary_key=True)  # 正規化，例如 JAL123
    airport_codes = models.CharField(max_length=128)              # VRS 原文，例如 RJTT-RJFF-RKSI
    from_airport = models.CharField(max_length=64)                # 「城市 (IATA)」，同 FR24 一樣
    to_airport = models.CharField(max_length=64)
    distance_km = models.FloatField()                             # 接收機到嗰段航線嘅最短距離

    class Meta:
        db_table = 'callsign_routes'

    def __str__(self):
        return f'{self.callsign} {self.from_airport}>{self.to_airport}'


class CallsignOperator(models.Model):
    """`callsign_operators`：callsign 頭三個字母（ICAO 代號）→ 航空公司名，每日重建（`import_vrs_routes`）。

    `enrich_operator` 用佢補 registry 嘅 operator（FR24 2026-05 之後查唔到）。
    source：`history` = 我哋歷史一向嘅寫法；`vrs` = VRS airlines 個名，用嘅時候要有旁證。
    規則睇 `src/vrs_lookup.py`。
    """

    designator = models.CharField(max_length=3, primary_key=True)   # 例如 ANA
    name = models.CharField(max_length=255)
    source = models.CharField(max_length=16)

    class Meta:
        db_table = 'callsign_operators'

    def __str__(self):
        return f'{self.designator} {self.name}'
