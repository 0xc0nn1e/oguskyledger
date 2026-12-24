"""每日稀客排行（首頁「今日稀客」同 /api/rare）。

每小時由 `refresh_stats_cache` 預先計好寫入 `data/rare-ranking.json`，web 只讀個檔。

稀有度：一架機喺 JST 日 D 嚟過，睇佢四樣嘢喺 D 之前有幾多日見過（d）——架機本身、機型、
航空公司、註冊地。之前越少日子見過，分數越高：

    surprisal(d, N) = log2((N + 1) / (d + 1))        N = D 之前有 pass 嘅日數
    score = 0.5 × 機身 + 1.0 × 機型 + 1.0 × 航空公司 + 0.5 × 註冊地

score >= MIN_SCORE 先入圍。N = 256 時，一架第一次嚟但機型、公司、註冊地都日日見嘅機啱啱 4.0 分
（呢類每日有八九架，唔應該霸住個榜）；新機型或者新航空公司再加 8 分，一定排頭。

航空公司按 callsign 代號（頭三個字母）分：用架機全歷史最多嗰個代號做 key，同一間公司嘅機先會
計埋一齊（registry 嘅公司名有啲機有、有啲冇，用名做 key 會將同一間公司分做兩邊）。
從來冇航班 callsign 嘅機：registry 個名如果係某個代號嘅公司名就同嗰個代號計埋一齊，否則用個名做 key。
顯示嘅名同首頁其他地方一樣：registry 個名 → 當日 pass 嘅公司名 → 代號喺我哋歷史入面嘅固定寫法
（callsign_operators 嘅 history）→ 代號本身。

registry 冇歷史版本，所以機型／公司／註冊地係用而家嘅值回溯全部歷史。
"""

import math
import time
from collections import Counter
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path

from django.conf import settings
from django.db import connection

from src import vrs_lookup
from tracking.models import FirstSeen
from tracking.services.json_snapshot import JsonFileCache, SnapshotUnavailable, write_json_atomic
from tracking.services.military import is_military
from tracking.services.queries import CATEGORY_GROUPS

RANK_VERSION = 1
CACHE_PATH = Path(settings.BASE_DIR) / 'data' / 'rare-ranking.json'
KEEP_DAYS = 14                # 計最近幾多日嘅榜
LIST_SIZE = 20                # 每日存頭幾多架（首頁預設顯示 10 架）
MIN_SCORE = 4.0
RARE_BITS = 3.0               # surprisal 過咗呢個數（之前見過嘅日數少過大約八分一）就有「罕見」badge
WEIGHTS = {'airframe': 0.5, 'type': 1.0, 'airline': 1.0, 'country': 0.5}
REASON_ORDER = ('type', 'airline', 'country', 'airframe')     # 同分時邊個做主因；亦係 badge 次序
SURFACE_CATEGORIES = frozenset(CATEGORY_GROUPS['ground'] + CATEGORY_GROUPS['obstacle'])
BADGES = tuple(f'{prefix}_{dim}' for prefix in ('new', 'rare') for dim in REASON_ORDER)
# first_seen 表嘅 kind → badge（收過「第一次見」push 嘅機，榜上面一定有對應 badge）
EVENT_BADGES = {FirstSeen.TYPE: 'new_type', FirstSeen.AIRLINE: 'new_airline', FirstSeen.AIRFRAME: 'new_airframe'}

JST = timezone(timedelta(hours=9))
_PLACEHOLDERS = frozenset({'', '-', '—', 'n/a', '(unknown)', 'unknown', '未知'})


class RareDayOutOfRange(Exception):
    """問嘅日子唔喺排行覆蓋嘅範圍。"""

    def __init__(self, available_from, available_to):
        super().__init__(f'{available_from}..{available_to}')
        self.available_from = available_from
        self.available_to = available_to


def clean(value):
    value = (value or '').strip()
    return '' if value.lower() in _PLACEHOLDERS else value


def surprisal(days_seen, n_days):
    """之前 n_days 日入面見過 days_seen 日 → 幾多 bit 嘅意外；None（冇呢樣資料）當 0。"""
    if days_seen is None:
        return 0.0
    return math.log2((n_days + 1) / (min(days_seen, n_days) + 1))


def airline_of(registry_operator, prefix_counts, prefix_names, name_codes=None):
    """回 `(key, 冇其他名嗰陣顯示乜)`；乜都冇回 None。

    prefix_counts：架機全歷史嘅 callsign 代號次數；prefix_names：`{代號: 我哋一向嘅寫法}`；
    name_codes：`{公司名: 代號}`（callsign_operators 全部）。
    """
    name = clean(registry_operator)
    if prefix_counts:
        code = min(prefix_counts.items(), key=lambda kv: (-kv[1], kv[0]))[0]
        return 'c:' + code, name or prefix_names.get(code) or code
    if not name:
        return None
    code = (name_codes or {}).get(name)
    return ('c:' + code if code else 'n:' + name), name


def score_visitor(seen, n_days):
    parts = {dim: surprisal(seen.get(dim), n_days) for dim in WEIGHTS}
    return sum(WEIGHTS[dim] * parts[dim] for dim in WEIGHTS), parts


def badges_for(seen, parts):
    out = []
    for dim in REASON_ORDER:
        days = seen.get(dim)
        if days is None:
            continue
        if days == 0:
            out.append('new_' + dim)
        elif dim == 'airframe':
            if days <= 2:
                out.append('rare_airframe')
        elif parts[dim] >= RARE_BITS:
            out.append('rare_' + dim)
    return out


def rank_day(visitors, n_days, *, list_size=None, min_score=None):
    """回 `(頭 list_size 架連 rank, 入圍總數)`。"""
    list_size = LIST_SIZE if list_size is None else list_size
    min_score = MIN_SCORE if min_score is None else min_score
    ranked = []
    for visitor in visitors:
        score, parts = score_visitor(visitor['seen'], n_days)
        if score < min_score:
            continue
        reason = max(REASON_ORDER, key=lambda dim: (WEIGHTS[dim] * parts[dim], -REASON_ORDER.index(dim)))
        badges = badges_for(visitor['seen'], parts) or ['rare_' + reason]
        ranked.append({**visitor, 'score': round(score, 2), 'badges': badges, 'reason': reason})
    ranked.sort(key=lambda item: (-item['score'], item['icao']))
    top = ranked[:list_size]
    for rank, item in enumerate(top, 1):
        item['rank'] = rank
    return top, len(ranked)


@dataclass
class History:
    days: list = field(default_factory=list)            # 有 pass 嘅 JST 日，升序
    day_icaos: dict = field(default_factory=dict)       # 日 → {icao}
    air_prefix: dict = field(default_factory=dict)      # icao → Counter(callsign 代號)
    details: dict = field(default_factory=dict)         # 日 → icao → 當日資料（只限要出榜嗰幾日）


def _parse(value):
    try:
        dt = datetime.fromisoformat(value)
    except (TypeError, ValueError):
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def collect_history(day_pairs, flight_counts, detail_rows):
    """由三個 query 嘅結果砌 History。

    day_pairs：`(icao, pass_date)`（全歷史，一對一行）；flight_counts：`(icao, flight, 次數)`（全歷史）；
    detail_rows：`(pass_date, icao, flight, category, first_seen, last_seen, operator)`（要出榜嗰幾日嘅 pass）。
    """
    history = History()
    for icao, day in day_pairs:
        history.day_icaos.setdefault(day, set()).add(icao)
    history.days = sorted(history.day_icaos)
    for icao, flight, count in flight_counts:
        code = vrs_lookup.designator(flight)
        if code:
            history.air_prefix.setdefault(icao, Counter())[code] += count
    for day, icao, flight, category, first_seen, last_seen, operator in detail_rows:
        entry = history.details.setdefault(day, {}).setdefault(
            icao, {'passes': 0, 'flights': Counter(), 'categories': Counter(), 'operators': Counter(),
                   'first': None, 'last': None})
        entry['passes'] += 1
        if clean(operator):
            entry['operators'][clean(operator)] += 1
        if (flight or '').strip():
            entry['flights'][flight.strip()] += 1
        if category:
            entry['categories'][category] += 1
        first, last = _parse(first_seen), _parse(last_seen)
        if first and (entry['first'] is None or first < entry['first']):
            entry['first'] = first
        if last and (entry['last'] is None or last > entry['last']):
            entry['last'] = last
    return history


def _top(counter):
    return min(counter.items(), key=lambda kv: (-kv[1], kv[0]))[0] if counter else ''


def _iso(dt):
    return dt.astimezone(timezone.utc).isoformat() if dt else None


def rank_history(history, registry, prefix_names, keep, *, name_codes=None, events=None,
                 military=is_military):
    """順住日子行一次：到要出榜嗰日先用「未計當日」嘅數排，排完先將當日計入。

    registry：`{icao: (registration, country, aircraft_type, operator)}`；keep：要出榜嘅日子（set）；
    events：`{日: [(kind, icao)]}`（first_seen 表），有就疊 badge。回 `{日: 當日結果}`。
    """
    air_key = {}
    for icaos in history.day_icaos.values():
        for icao in icaos:
            if icao not in air_key:
                operator = registry[icao][3] if icao in registry else ''
                air_key[icao] = airline_of(operator, history.air_prefix.get(icao), prefix_names, name_codes)

    seen_days = {dim: Counter() for dim in WEIGHTS}
    result = {}
    for n_days, day in enumerate(history.days):
        icaos = history.day_icaos[day]
        if day in keep:
            visitors = []
            for icao in icaos:
                if icao.startswith('~'):
                    continue        # 唔係 ICAO 地址
                registration, country, aircraft_type, operator = registry.get(icao) or ('', '', '', '')
                entry = (history.details.get(day) or {}).get(icao)
                if entry is None:
                    continue
                if _top(entry['categories']) in SURFACE_CATEGORIES:
                    continue        # 地面車／障礙物
                flight = _top(entry['flights'])
                if not (registration or aircraft_type or flight):
                    continue        # 完全認唔到身份嘅 hex 唔排
                airline = air_key[icao]
                visitors.append({
                    'icao': icao, 'registration': registration, 'type': aircraft_type, 'country': country,
                    'airline': operator or _top(entry['operators']) or (airline[1] if airline else ''),
                    'flight': flight, 'passes': entry['passes'],
                    'first_seen': _iso(entry['first']), 'last_seen': _iso(entry['last']),
                    'military': bool(military(icao)),
                    'seen': {'airframe': seen_days['airframe'].get(icao, 0),
                             'type': seen_days['type'].get(aircraft_type, 0) if aircraft_type else None,
                             'airline': seen_days['airline'].get(airline[0], 0) if airline else None,
                             'country': seen_days['country'].get(country, 0) if country else None},
                })
            items, qualified = rank_day(visitors, n_days)
            counts = {f'new_{dim}': sum(1 for v in visitors if v['seen'][dim] == 0) for dim in REASON_ORDER}
            result[day] = {'baseline_days': n_days, 'visitors': len(icaos), 'qualified': qualified,
                           'counts': counts, 'items': items}
            overlay_events(result[day], (events or {}).get(day) or [])

        types, airlines, countries = set(), set(), set()
        for icao in icaos:
            seen_days['airframe'][icao] += 1
            if icao in registry:
                _, country, aircraft_type, _ = registry[icao]
                if aircraft_type:
                    types.add(aircraft_type)
                if country:
                    countries.add(country)
            if air_key.get(icao):
                airlines.add(air_key[icao][0])
        seen_days['type'].update(types)
        seen_days['airline'].update(airlines)
        seen_days['country'].update(countries)
    return result


def overlay_events(day_result, events):
    """「第一次見」記錄 → 幫榜上面嗰架機補 badge（唔改分數同次序）。events：`[(kind, icao)]`。"""
    by_icao = {}
    for kind, icao in events:
        if kind in EVENT_BADGES:
            by_icao.setdefault(icao, set()).add(EVENT_BADGES[kind])
    for item in day_result['items']:
        extra = by_icao.get(item['icao'], set()) - set(item['badges'])
        if extra:
            item['badges'] = sorted(set(item['badges']) | extra, key=BADGES.index)


# ---- DB / 檔案 -------------------------------------------------------------

def _jst_bounds(day):
    start = datetime.strptime(day, '%Y-%m-%d').replace(tzinfo=JST)
    return start, start + timedelta(days=1)


def load_first_seen_events(days):
    """`{日: [(kind, icao)]}`：嗰幾日即時認出嚟嘅「第一次見」。

    status 係 history 嘅唔計：嗰啲係由舊資料補返嘅記錄，日子未必係真正第一次（榜自己會由 pass 歷史計）。
    """
    if not days:
        return {}
    start, _ = _jst_bounds(min(days))
    _, end = _jst_bounds(max(days))
    out = {}
    rows = (FirstSeen.objects.filter(seen_at__gte=start, seen_at__lt=end)
            .exclude(status=FirstSeen.HISTORY).values_list('kind', 'icao', 'seen_at'))
    for kind, icao, seen_at in rows:
        out.setdefault(seen_at.astimezone(JST).strftime('%Y-%m-%d'), []).append((kind, icao))
    return out


def refresh_rare_ranking():
    """重新計最近 KEEP_DAYS 日嘅榜，原子寫入 CACHE_PATH。"""
    started = time.monotonic()
    with connection.cursor() as cur:
        cur.execute('SELECT icao, pass_date FROM aircraft_passes GROUP BY icao, pass_date')
        day_pairs = cur.fetchall()
        keep = sorted({day for _, day in day_pairs})[-KEEP_DAYS:]
        cur.execute("SELECT icao, flight, COUNT(*) FROM aircraft_passes "
                    "WHERE flight IS NOT NULL AND flight <> '' GROUP BY icao, flight")
        flight_counts = cur.fetchall()
        detail_rows = []
        if keep:
            cur.execute('SELECT pass_date, icao, flight, category, first_seen, last_seen, operator '
                        'FROM aircraft_passes WHERE pass_date >= %s', [keep[0]])
            detail_rows = cur.fetchall()
        cur.execute('SELECT icao, registration, country, aircraft_type, operator FROM aircraft_registry_cache')
        registry = {r[0]: (clean(r[1]), clean(r[2]), clean(r[3]).upper(), clean(r[4])) for r in cur.fetchall()}
        cur.execute('SELECT designator, name, source FROM callsign_operators ORDER BY designator DESC')
        operators = cur.fetchall()
    # 顯示只信我哋歷史一向嘅寫法（VRS 個名冇旁證會撞錯）；將名對返代號就用全部
    prefix_names = {code: name for code, name, source in operators if source == 'history'}
    name_codes = {name: code for code, name, _ in operators}
    history = collect_history(day_pairs, flight_counts, detail_rows)
    days = rank_history(history, registry, prefix_names, set(keep), name_codes=name_codes,
                        events=load_first_seen_events(keep))
    snapshot = {
        'version': RANK_VERSION,
        'generated_at': datetime.now(timezone.utc).isoformat(),
        'duration_seconds': round(time.monotonic() - started, 3),
        'keep_days': KEEP_DAYS, 'min_score': MIN_SCORE, 'weights': WEIGHTS,
        'days': days,
    }
    write_json_atomic(CACHE_PATH, snapshot)
    return snapshot


def _valid(snapshot):
    return (isinstance(snapshot, dict) and snapshot.get('version') == RANK_VERSION
            and isinstance(snapshot.get('days'), dict))


_CACHE = JsonFileCache(CACHE_PATH, _valid)


def load_ranking():
    return _CACHE.load()


def get_day(day, *, today_jst=None):
    """某日嘅榜（/api/rare 嘅 payload）。

    快照未有／版本唔啱 → SnapshotUnavailable；日子早過最舊嗰日或者遲過今日 → RareDayOutOfRange；
    喺範圍內但未計（例如啱啱過咗午夜）→ `pending: true`、冇行。
    """
    snapshot = load_ranking()
    today = today_jst or datetime.now(JST).strftime('%Y-%m-%d')
    days = snapshot['days']
    available_from = min(days) if days else today
    if day > today or day < available_from:
        raise RareDayOutOfRange(available_from, today)
    entry = days.get(day)
    payload = {'day': day, 'generated_at': snapshot.get('generated_at', ''), 'pending': entry is None,
               'available': {'from': available_from, 'to': today}}
    payload.update(entry or {'baseline_days': None, 'visitors': 0, 'qualified': 0, 'counts': {}, 'items': []})
    return payload


__all__ = ['CACHE_PATH', 'RareDayOutOfRange', 'SnapshotUnavailable', 'get_day', 'load_ranking',
           'refresh_rare_ranking']
