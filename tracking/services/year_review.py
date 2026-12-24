"""年度回顧（/year/<年>/ 同 /api/year/<年>）。

每日由 `daily_maintenance` 計一次，寫入 `data/year-review/<年>.json`；web 只讀個檔，request 入面冇 SQL。

- 範圍：JST 日，由 1 月 1 日計到尋日（今年）或者 12 月 31 日。翌年 1 月 8 日之後定稿（`final`），
  唔再每日重算；`manage.py refresh_year_review --force` 隨時重算得返。
- 機型、註冊號、註冊地用 registry（機身級，冇歷史版本）。航空公司逐個 pass 定：pass 自己嘅公司名 →
  registry 嘅公司名 → callsign 代號喺我哋歷史入面嘅固定寫法（callsign_operators 嘅 history）；
  都冇就唔入航空公司排行（頁底寫明對到幾多 %）。
- 最遠距離：aircraft_passes 冇座標，所以由 raw 存檔（`data/raw-archive/`，2026-10 起）同接收機歷史
  鏡像（`data/globe_history/`，2026-04 起，每 15 秒一點）逐日計，同一日兩邊都有就取遠嗰個。同公開版
  覆蓋圖一樣，成個計算都唔掂接收機真座標，淨係用化整到 0.05° 格嘅圓心，出到去嘅 km 係整數；唔出方位、
  唔出座標、唔出時分。單獨一點唔計（要同一架機相鄰嗰點佐證），免得一粒爛座標變咗全年紀錄。
"""

import gzip
import hashlib
import json
import re
import time
from collections import Counter, defaultdict
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

from django.conf import settings
from django.db import connection

from src import feed_filters, raw_archive, vrs_lookup
from tracking.services import globe_heatmap, globe_history
from tracking.services.coverage_history import SLICE_SLACK_S
from tracking.services.incidents import _haversine_km
from tracking.services.json_snapshot import JsonFileCache, SnapshotUnavailable, write_json_atomic
from tracking.services.military import is_military
from tracking.services.queries import COVERAGE_MAX_KM, COVERAGE_PUBLIC_GRID_DEG
from tracking.services.rare_ranking import clean

SNAPSHOT_VERSION = 1
YEAR_DIR = Path(settings.BASE_DIR) / 'data' / 'year-review'
RANGE_CACHE_PATH = YEAR_DIR / 'range-cache.json'      # 內部用，唔 serve
RANGE_CACHE_VERSION = 1
FREEZE_GRACE_DAYS = 7         # 翌年 1 月頭幾日仲會重算（build_passes 重寫最近 3 日、raw 存檔翌日先齊）
DEFAULT_MIN_DAYS = 30         # /year/ 預設去最新一個有咁多日資料嘅年（1 月頭唔好跳去得幾日嘅新年）
TOP_N = 10
RARE_N = 10
RARE_AIRCRAFT_N = 15
DAY_N = 5
MIL_N = 5
CORROBORATE_GAP_S = 1200
CORROBORATE_MAX_KT = 1.25 * feed_filters.MAX_GS_KT
PASS_COLUMNS = ('icao', 'flight', 'operator', 'category', 'first_seen', 'last_seen',
                'max_alt_baro', 'max_gs', 'from_airport', 'to_airport')
HELI_CATEGORY = 'A7'

JST = timezone(timedelta(hours=9))
_YEAR_FILE = re.compile(r'^(\d{4})\.json$')
_LATEST = datetime.max.replace(tzinfo=timezone.utc)
_UNREGISTERED = ('', '', '', '')


def _parse(value):
    try:
        dt = datetime.fromisoformat(value)
    except (TypeError, ValueError):
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def _pct(part, whole):
    return round(100 * part / whole, 1) if whole else 0.0


# ---- 聚合（純函數／class，唔掂 DB、唔掂檔案）--------------------------------

class YearAggregator:
    """逐日餵 pass（`add_day`），最後 `result()` 出成份回顧。"""

    def __init__(self, year, registry, prefix_names=None):
        self.year = year
        self.registry = registry                # icao → (registration, country, aircraft_type, operator)，已 clean
        self.prefix_names = prefix_names or {}  # callsign 代號 → 我哋一向嘅公司名寫法
        self.passes = 0
        self.day_passes = {}
        self.day_aircraft = {}
        self.month_aircraft = defaultdict(set)
        self.ac_passes = Counter()
        self.ac_days = Counter()
        self.ac_first = {}                      # icao → 呢年第一日
        self.ac_airline = defaultdict(Counter)
        self.airline_passes = Counter()
        self.airline_aircraft = defaultdict(set)
        self.hours = [0] * 24
        self.routes = Counter()
        self.heli_aircraft = set()
        self.heli_passes = 0
        self.heli_days = {}
        self.mil_passes = Counter()
        self.best = {}                          # 紀錄種類 → (排序 key, 資料)
        self.first_pass = None

    def _reg(self, icao):
        return self.registry.get(icao) or _UNREGISTERED

    def add_day(self, day, rows):
        """rows 欄位次序 = PASS_COLUMNS。"""
        todays, helis = set(), set()
        for icao, flight, operator, category, first_seen, last_seen, max_alt, max_gs, origin, destination in rows:
            todays.add(icao)
            self.ac_passes[icao] += 1
            flight = (flight or '').strip()
            name = (clean(operator) or self._reg(icao)[3]
                    or self.prefix_names.get(vrs_lookup.designator(flight), ''))
            if name:
                self.airline_passes[name] += 1
                self.airline_aircraft[name].add(icao)
                self.ac_airline[icao][name] += 1
            first, last = _parse(first_seen), _parse(last_seen)
            if first:
                self.hours[first.astimezone(JST).hour] += 1
                key = (first, icao)
                if self.first_pass is None or key < self.first_pass[0]:
                    self.first_pass = (key, flight)
            origin, destination = clean(origin), clean(destination)
            if origin and destination:
                self.routes[(origin, destination)] += 1
            if category == HELI_CATEGORY:
                helis.add(icao)
                self.heli_passes += 1
            if is_military(icao):
                self.mil_passes[icao] += 1
            if first and last:
                self._record('longest', (last - first).total_seconds(), first, icao, flight, day)
            if max_gs is not None and float(max_gs) <= feed_filters.MAX_GS_KT:
                self._record('fastest', float(max_gs), first, icao, flight, day)
            if max_alt is not None and float(max_alt) <= feed_filters.ALT_BARO_RANGE[1]:
                self._record('highest', float(max_alt), first, icao, flight, day)
        self.passes += len(rows)
        self.day_passes[day] = len(rows)
        self.day_aircraft[day] = len(todays)
        self.month_aircraft[day[:7]] |= todays
        for icao in todays:
            self.ac_days[icao] += 1
            self.ac_first.setdefault(icao, day)
        if helis:
            self.heli_days[day] = len(helis)
            self.heli_aircraft |= helis

    def _record(self, kind, value, first, icao, flight, day):
        # 打和：早嗰個先，再按 icao
        key = (-value, first or _LATEST, icao)
        best = self.best.get(kind)
        if best is None or key < best[0]:
            self.best[kind] = (key, {'icao': icao, 'flight': flight, 'date': day, 'value': value})

    def identity(self, icao):
        registration, country, aircraft_type, operator = self._reg(icao)
        names = self.ac_airline.get(icao)
        airline = operator or (min(names.items(), key=lambda kv: (-kv[1], kv[0]))[0] if names else '')
        return {'icao': icao, 'registration': registration, 'type': aircraft_type, 'airline': airline,
                'country': country}

    def result(self, *, first_day_by_icao=None, data_since=None):
        """回顧內容（dict）；成年冇資料回 None。first_day_by_icao：每架機全歷史第一日（計「新出現」用）。"""
        days = sorted(self.day_passes)
        if not days:
            return None
        identity = self.identity
        type_passes, type_aircraft = Counter(), defaultdict(set)
        country_passes, country_aircraft = Counter(), Counter()
        for icao, count in self.ac_passes.items():
            _, country, aircraft_type, _ = self._reg(icao)
            if aircraft_type:
                type_passes[aircraft_type] += count
                type_aircraft[aircraft_type].add(icao)
            if country:
                country_passes[country] += count
                country_aircraft[country] += 1

        new_by_month = Counter()
        for icao, first_day in self.ac_first.items():
            first_ever = (first_day_by_icao or {}).get(icao) or first_day
            if first_ever[:4] == str(self.year):
                new_by_month[first_ever[:7]] += 1
        months = []
        for month in sorted(self.month_aircraft):
            month_days = [d for d in days if d[:7] == month]
            months.append({'month': month, 'passes': sum(self.day_passes[d] for d in month_days),
                           'aircraft': len(self.month_aircraft[month]), 'days': len(month_days),
                           'new_aircraft': new_by_month.get(month, 0)})

        def example(icaos, weight):
            icao = min(icaos, key=lambda i: (-weight(i), i))
            return {'icao': icao, 'registration': self._reg(icao)[0], 'type': self._reg(icao)[2],
                    'date': self.ac_first[icao]}

        def latest(icaos):
            return max(self.ac_first[i] for i in icaos)

        def ranked(passes, aircraft, limit, *, rare=False):
            # 稀有：pass 少先、架數少先；打和（好多都係得 1 次）就近期嗰個先
            key = ((lambda kv: (kv[1], len(aircraft[kv[0]]), -date.fromisoformat(latest(aircraft[kv[0]])).toordinal(),
                                kv[0]))
                   if rare else (lambda kv: (-kv[1], kv[0])))
            out = []
            for name, count in sorted(passes.items(), key=key)[:limit]:
                item = {'name': name, 'passes': count, 'aircraft': len(aircraft[name])}
                if rare:
                    item['example'] = example(aircraft[name], lambda i: self.ac_passes[i])
                out.append(item)
            return out

        # 全年只通過一次、又有註冊號同機型嘅機：同款機愈少愈稀有，再近期嗰個先
        once = [icao for icao, count in self.ac_passes.items()
                if count == 1 and self._reg(icao)[0] and self._reg(icao)[2]]
        once.sort(key=lambda icao: (len(type_aircraft[self._reg(icao)[2]]),
                                    -date.fromisoformat(self.ac_first[icao]).toordinal(), icao))

        records = {}
        for kind, field in (('highest', 'alt_ft'), ('fastest', 'gs_kt'), ('longest', 'seconds')):
            if kind in self.best:
                data = self.best[kind][1]
                value = round(data['value'], 1) if kind == 'fastest' else round(data['value'])
                records[kind] = {**identity(data['icao']), 'flight': data['flight'], 'date': data['date'],
                                 field: value}
        if 'highest' in records:
            # 等於 ingest 嘅上限即係「去到上限」，唔好扮係準確紀錄
            records['highest']['alt_capped'] = records['highest']['alt_ft'] >= feed_filters.ALT_BARO_RANGE[1]
        if self.first_pass:
            (first, icao), flight = self.first_pass
            records['first_pass'] = {**identity(icao), 'flight': flight,
                                     'at': first.astimezone(timezone.utc).isoformat()}

        best_heli = min(self.heli_days.items(), key=lambda kv: (-kv[1], kv[0])) if self.heli_days else None
        return {
            'period': {'from': days[0], 'to': days[-1], 'days': len(days), 'data_since': data_since,
                       'partial': bool(data_since and data_since > f'{self.year}-01-01')},
            'totals': {'passes': self.passes, 'aircraft': len(self.ac_passes), 'types': len(type_passes),
                       'airlines': len(self.airline_passes), 'countries': len(country_aircraft),
                       'routes': len(self.routes)},
            'quality': {'airline_known_pct': _pct(sum(self.airline_passes.values()), self.passes),
                        'type_known_pct': _pct(sum(type_passes.values()), self.passes),
                        'route_known_pct': _pct(sum(self.routes.values()), self.passes)},
            'months': months,
            'calendar': [{'date': d, 'count': self.day_passes[d]} for d in days],
            'hours': self.hours,
            'busiest_days': [{'date': d, 'passes': self.day_passes[d], 'aircraft': self.day_aircraft[d]}
                             for d in sorted(days, key=lambda d: (-self.day_passes[d], d))[:DAY_N]],
            'most_aircraft_days': [{'date': d, 'aircraft': self.day_aircraft[d], 'passes': self.day_passes[d]}
                                   for d in sorted(days, key=lambda d: (-self.day_aircraft[d], d))[:DAY_N]],
            'aircraft': {
                'top': [{**identity(icao), 'passes': count, 'days': self.ac_days[icao]}
                        for icao, count in sorted(self.ac_passes.items(), key=lambda kv: (-kv[1], kv[0]))[:TOP_N]],
                'once': {'one_pass': sum(1 for n in self.ac_passes.values() if n == 1),
                         'one_day': sum(1 for n in self.ac_days.values() if n == 1)},
                'rare': [{**identity(icao), 'date': self.ac_first[icao],
                          'type_airframes': len(type_aircraft[self._reg(icao)[2]])}
                         for icao in once[:RARE_AIRCRAFT_N]],
            },
            'types': {'top': ranked(type_passes, type_aircraft, TOP_N),
                      'rare': ranked(type_passes, type_aircraft, RARE_N, rare=True),
                      'once': sum(1 for n in type_passes.values() if n == 1)},
            'airlines': {'top': ranked(self.airline_passes, self.airline_aircraft, TOP_N),
                         'rare': ranked(self.airline_passes, self.airline_aircraft, RARE_N, rare=True),
                         'once': sum(1 for n in self.airline_passes.values() if n == 1)},
            'countries': {'top': [{'name': name, 'aircraft': count, 'passes': country_passes[name]}
                                  for name, count in sorted(country_aircraft.items(),
                                                            key=lambda kv: (-kv[1], kv[0]))[:TOP_N]]},
            'routes': {'top': [{'from': pair[0], 'to': pair[1], 'passes': count}
                               for pair, count in sorted(self.routes.items(),
                                                         key=lambda kv: (-kv[1], kv[0]))[:TOP_N]]},
            'records': records,
            'military': {'aircraft': len(self.mil_passes), 'passes': sum(self.mil_passes.values()),
                         'top': [{**identity(icao), 'passes': count, 'days': self.ac_days[icao]}
                                 for icao, count in sorted(self.mil_passes.items(),
                                                           key=lambda kv: (-kv[1], kv[0]))[:MIL_N]]},
            'helicopters': {'aircraft': len(self.heli_aircraft), 'passes': self.heli_passes,
                            'best_day': {'date': best_heli[0], 'aircraft': best_heli[1]} if best_heli else None},
        }


def year_state(year, today, grace_days=FREEZE_GRACE_DAYS):
    """`future` | `running`（今年）| `settling`（翌年頭幾日，仲重算）| `closed`（定稿）。"""
    if today.year < year:
        return 'future'
    if today.year == year:
        return 'running'
    if today < date(year + 1, 1, 1) + timedelta(days=grace_days):
        return 'settling'
    return 'closed'


def default_year(days_by_year, min_days=DEFAULT_MIN_DAYS):
    """由新到舊揀第一個夠 min_days 日資料嘅年；全部唔夠就揀最新；冇年份回 None。"""
    years = sorted(days_by_year, reverse=True)
    for year in years:
        if days_by_year[year] >= min_days:
            return year
    return years[0] if years else None


# ---- 最遠距離（由 raw 存檔同接收機歷史鏡像計）----------------------------------

def public_centre():
    """公開計算用嘅圓心：接收機座標化整到 0.05° 格（同公開版覆蓋圖同一個做法）；冇設定回 None。"""
    rx = settings.PLANE_HISTORY.get('receiver') or {}
    lat, lon = rx.get('lat'), rx.get('lon')
    if lat is None or lon is None:
        return None
    grid = COVERAGE_PUBLIC_GRID_DEG
    return round(lat / grid) * grid, round(lon / grid) * grid


def summarise_positions(points, centre, slack_s=0):
    """`(epoch 秒, icao, lat, lon, flight)` → `{JST 日: {'km', 'icao', 'flight'}}`（每日最遠嗰點）。

    超過 COVERAGE_MAX_KM 嘅唔計；一點要有同一架機時間上相鄰嘅點佐證先計：相隔唔過 CORROBORATE_GAP_S、
    兩點之間推算速度唔過 CORROBORATE_MAX_KT、鄰點自己都喺上限之內。slack_s：時間戳可以遲幾多秒
    （鏡像嘅位置最多舊成一格，睇 coverage_history.SLICE_SLACK_S），推算速度嗰陣當多咗呢段時間。
    """
    tracks = defaultdict(list)
    for ts, icao, lat, lon, flight in points:
        tracks[icao].append((ts, lat, lon, flight))
    best = {}
    for icao, track in tracks.items():
        track.sort(key=lambda p: p[0])
        distances = [_haversine_km(centre[0], centre[1], lat, lon) for _, lat, lon, _ in track]
        for i, (ts, lat, lon, flight) in enumerate(track):
            km = distances[i]
            if km > COVERAGE_MAX_KM:
                continue
            for j in (i - 1, i + 1):
                if not 0 <= j < len(track) or distances[j] > COVERAGE_MAX_KM:
                    continue
                gap = abs(track[j][0] - ts)
                if not 0 < gap <= CORROBORATE_GAP_S:
                    continue
                knots = _haversine_km(lat, lon, track[j][1], track[j][2]) / ((gap + slack_s) / 3600) / 1.852
                if knots <= CORROBORATE_MAX_KT:
                    break
            else:
                continue
            day = datetime.fromtimestamp(ts, JST).strftime('%Y-%m-%d')
            if day not in best or km > best[day]['km']:
                best[day] = {'km': round(km, 3), 'icao': icao, 'flight': (flight or '').strip()}
    return best


def iter_archive_positions(path):
    """raw 存檔一日嘅檔 → `(epoch 秒, icao, lat, lon, flight)`（淨係有座標嘅行）。"""
    with gzip.open(path, 'rt', encoding='utf-8') as fh:
        for line in fh:
            row = json.loads(line)
            if row.get('lat') is None or row.get('lon') is None:
                continue
            seen = _parse(row.get('seen_at'))
            if seen:
                yield seen.timestamp(), row['icao'], float(row['lat']), float(row['lon']), row.get('flight')


def iter_mirror_positions(day, root=None):
    """接收機歷史鏡像一個 UTC 日 → `(epoch 秒, icao, lat, lon, flight)`。

    heatmap 嘅 callsign 係另外一筆（唔係每個位置都跟住）：用同一個半小時檔入面嗰架機最後報嗰個。
    """
    for raw in globe_history.day_raws(day, root):
        flights = {key: text for _ts, key, text, _squawk in globe_heatmap.callsigns(raw) if text}
        for ts, key, lat, lon, *_rest in globe_heatmap.positions(raw):
            yield ts, globe_heatmap.icao_str(key), lat, lon, flights.get(key, '')


def range_days(centre, archive_dir=None, mirror_root=None):
    """`{JST 日: {'km', 'icao', 'flight'}}`：每個 JST 日最遠嗰點（raw 存檔同鏡像取遠嗰個）。

    逐個 UTC 日計一次就 cache 低（RANGE_CACHE_PATH）：存檔睇檔案大細同 mtime，鏡像睇嗰日啲檔嘅指紋
    （未齊嘅日子每晚多咗檔就重計）；圓心改咗全部重讀。
    """
    key = hashlib.sha256(
        f'{centre[0]:.4f},{centre[1]:.4f},{COVERAGE_MAX_KM},{CORROBORATE_GAP_S}'.encode()).hexdigest()[:16]
    try:
        cache = json.loads(RANGE_CACHE_PATH.read_text(encoding='utf-8'))
    except (OSError, ValueError):
        cache = {}
    usable = (cache.get('version'), cache.get('centre')) == (RANGE_CACHE_VERSION, key)
    cached = (cache.get('days') or {}) if usable else {}
    mirror_cached = (cache.get('mirror') or {}) if usable else {}
    days, mirror, changed = {}, {}, False
    for day in sorted(raw_archive.archived_days(archive_dir)):
        path = raw_archive.archive_path(day, archive_dir)
        stat = path.stat()
        entry = cached.get(day.isoformat())
        if not entry or (entry.get('size'), entry.get('mtime_ns')) != (stat.st_size, stat.st_mtime_ns):
            entry = {'size': stat.st_size, 'mtime_ns': stat.st_mtime_ns,
                     'by_jst': summarise_positions(iter_archive_positions(path), centre)}
            changed = True
        days[day.isoformat()] = entry
    for day in globe_history.mirror_days(mirror_root):
        signature = globe_history.day_signature(day, mirror_root)
        entry = mirror_cached.get(day.isoformat())
        if not entry or entry.get('sig') != signature:
            entry = {'sig': signature,
                     'by_jst': summarise_positions(iter_mirror_positions(day, mirror_root), centre,
                                                   slack_s=SLICE_SLACK_S)}
            changed = True
        mirror[day.isoformat()] = entry
    if changed or set(days) != set(cached) or set(mirror) != set(mirror_cached):
        write_json_atomic(RANGE_CACHE_PATH, {'version': RANGE_CACHE_VERSION, 'centre': key, 'days': days,
                                             'mirror': mirror})
    best = {}
    for entry in (*days.values(), *mirror.values()):     # 一個 JST 日跨兩個 UTC 日嘅檔，亦可以兩個來源都有
        for jst_day, item in entry['by_jst'].items():
            if jst_day not in best or item['km'] > best[jst_day]['km']:
                best[jst_day] = item
    return best


def range_block(year, through, identity, archive_dir=None):
    """回顧入面「接收距離」嗰段。計唔到就 `{'available': False, 'reason': ...}`。"""
    centre = public_centre()
    if centre is None:
        return {'available': False, 'reason': 'no_receiver_position'}
    best = {day: item for day, item in range_days(centre, archive_dir).items()
            if day[:4] == str(year) and day <= through}
    if not best:
        return {'available': False, 'reason': 'no_points'}
    top_day = min(best, key=lambda d: (-best[d]['km'], d))
    monthly = {}
    for day, item in best.items():
        monthly[day[:7]] = max(monthly.get(day[:7], 0), item['km'])
    return {'available': True,
            'coverage': {'from': min(best), 'to': max(best), 'days': len(best)},
            'farthest': {**identity(best[top_day]['icao']), 'flight': best[top_day]['flight'],
                         'date': top_day, 'km': round(best[top_day]['km'])},
            'monthly': [{'month': month, 'km': round(km)} for month, km in sorted(monthly.items())]}


# ---- DB / 檔案 -------------------------------------------------------------

def build_snapshot(year, *, today=None, final=False, archive_dir=None):
    """計一年嘅回顧（dict）；嗰年未有完整一日嘅資料回 None。"""
    started = time.monotonic()
    today = today or datetime.now(JST).date()
    through = min(date(year, 12, 31), today - timedelta(days=1))
    if through < date(year, 1, 1):
        return None
    with connection.cursor() as cur:
        cur.execute('SELECT icao, registration, country, aircraft_type, operator FROM aircraft_registry_cache')
        registry = {r[0]: (clean(r[1]), clean(r[2]), clean(r[3]).upper(), clean(r[4])) for r in cur.fetchall()}
        cur.execute("SELECT designator, name FROM callsign_operators WHERE source = 'history'")
        aggregator = YearAggregator(year, registry, dict(cur.fetchall()))
        cur.execute('SELECT MIN(pass_date) FROM aircraft_passes')
        data_since = cur.fetchone()[0]
        cur.execute('SELECT DISTINCT pass_date FROM aircraft_passes WHERE pass_date >= %s AND pass_date <= %s '
                    'ORDER BY pass_date', [f'{year}-01-01', through.isoformat()])
        days = [r[0] for r in cur.fetchall()]
        for day in days:        # 逐日讀（食 idx_passes_date），餵完就掉，唔會成年嘅 row 一齊擺喺記憶體
            cur.execute(f'SELECT {", ".join(PASS_COLUMNS)} FROM aircraft_passes WHERE pass_date = %s', [day])
            aggregator.add_day(day, cur.fetchall())
        cur.execute('SELECT icao, MIN(pass_date) FROM aircraft_passes GROUP BY icao')
        first_day_by_icao = dict(cur.fetchall())
    body = aggregator.result(first_day_by_icao=first_day_by_icao, data_since=data_since)
    if body is None:
        return None
    body['range'] = range_block(year, through.isoformat(), aggregator.identity, archive_dir)
    return {'version': SNAPSHOT_VERSION, 'year': year, 'generated_at': datetime.now(timezone.utc).isoformat(),
            'duration_seconds': round(time.monotonic() - started, 3), 'final': final, **body}


def snapshot_path(year):
    return YEAR_DIR / f'{int(year)}.json'


def available_years():
    """已經計好嘅年份（升序）。只認 `<四位數>.json`，所以 range-cache.json 唔會撞。"""
    if not YEAR_DIR.is_dir():
        return []
    return sorted(int(m.group(1)) for m in (_YEAR_FILE.match(p.name) for p in YEAR_DIR.iterdir()) if m)


_CACHES = {}


def load_snapshot(year):
    """讀某年嘅回顧；未計或者版本唔啱 raise SnapshotUnavailable。"""
    year = int(year)
    cache = _CACHES.get(year)
    if cache is None or cache.path != snapshot_path(year):
        cache = _CACHES[year] = JsonFileCache(
            snapshot_path(year),
            lambda s: isinstance(s, dict) and s.get('version') == SNAPSHOT_VERSION and s.get('year') == year)
    return cache.load()


def refresh_year(year, *, force=False, today=None, archive_dir=None):
    """計一年並寫檔。回 `{'year', 'action', ...}`；action = refreshed | frozen | skipped_final | no_data。"""
    today = today or datetime.now(JST).date()
    state = year_state(year, today)
    if state == 'future':
        return {'year': year, 'action': 'no_data'}
    final = state == 'closed'
    if final and not force:
        try:
            if load_snapshot(year).get('final'):
                return {'year': year, 'action': 'skipped_final'}
        except SnapshotUnavailable:
            pass
    snapshot = build_snapshot(year, today=today, final=final, archive_dir=archive_dir)
    if snapshot is None:
        return {'year': year, 'action': 'no_data'}
    write_json_atomic(snapshot_path(year), snapshot)
    return {'year': year, 'action': 'frozen' if final else 'refreshed',
            'duration_seconds': snapshot['duration_seconds'], 'days': snapshot['period']['days'],
            'passes': snapshot['totals']['passes'], 'range': snapshot['range'].get('reason', 'ok')}


def refresh_due_years(*, force=False, today=None, archive_dir=None):
    """由資料最早嗰年計到今年，逐年 refresh_year()。"""
    today = today or datetime.now(JST).date()
    with connection.cursor() as cur:
        cur.execute('SELECT MIN(pass_date) FROM aircraft_passes')
        first = cur.fetchone()[0]
    if not first:
        return []
    return [refresh_year(year, force=force, today=today, archive_dir=archive_dir)
            for year in range(int(first[:4]), today.year + 1)]


__all__ = ['SnapshotUnavailable', 'YearAggregator', 'available_years', 'build_snapshot', 'default_year',
           'load_snapshot', 'refresh_due_years', 'refresh_year', 'year_state']
