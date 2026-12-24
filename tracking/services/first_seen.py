"""「第一次見」push：新機型、新航空公司、新註冊號。ingest_pipeline 每輪跑完之後行一次。

`first_seen` 表每個（kind, value）一行，記低第一次見嘅時間同邊架機帶嚟：

- airframe：ICAO hex（一架機／一個註冊號）
- type：ICAO 機型碼（registry 嘅 aircraft_type）
- airline：callsign 頭三個字母（ICAO 航空公司代號）

規則：

- 近 LOOKBACK_SECONDS 入面至少見過 MIN_ROWS 行先當真；單獨一行可能係解碼錯。
- 新機身要 registry 有登記先算（冇登記嘅 hex 多數係雜訊）。登記未到就下一輪再睇，
  過咗 LOOKBACK_SECONDS 都未有就算數，唔記低。
- 新機頭一兩分鐘成日未有 callsign：等到有（或者等夠 SETTLE_SECONDS）先推，
  咁「新航空公司」可以同一個 push 講埋，唔使一架機推兩次。
- 新航空公司：代號要喺 callsign_operators。架機本身已經有第二間公司嘅名就當 callsign 打錯
  （例如 Air Do 嘅機廣播 AOO11）；實測 60 日入面 29 個新代號有 7 個係咁。
- 其實以前見過（有舊 pass）但表入面冇：靜靜哋補做 history，唔 push。
- 一架機一個 push，列晒佢新喺邊度；每輪最多 MAX_PER_RUN 個，其餘下一輪。
- 送唔到隔 RETRY_MINUTES 再試，試夠 MAX_ATTEMPTS 次就放棄（記做 failed）。
- DB 歷史未夠 LEARNING_DAYS 日（新裝）：樣樣都係第一次，全部記做 history 唔 push。

開關：SiteConfig.first_seen_type_enabled / first_seen_airline_enabled / first_seen_airframe_enabled
（/push-rules/ 「系統提示」）。開關淨係管 push；偵測同記錄一定做，表先會齊。
"""

from collections import Counter
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone

from django.db import connection

from src import vrs_lookup
from tracking.models import FirstSeen
from tracking.services.queries import category_group
from tracking.services.squawk_alert import callsign_route

AIRFRAME, TYPE, AIRLINE = FirstSeen.AIRFRAME, FirstSeen.TYPE, FirstSeen.AIRLINE
# push 入面嘅講法，同埋排嘅次序（最稀有嘅行先）
KIND_TEXT = {TYPE: '新機型', AIRLINE: '新航空公司', AIRFRAME: '新註冊號'}
LABEL = 'FIRST-SEEN'          # push_log.label

LOOKBACK_SECONDS = 900        # 睇返幾耐嘅 raw：登記通常幾分鐘內補到
MIN_ROWS = 2                  # 至少見過幾多行先信
SETTLE_SECONDS = 170          # 新機等 callsign／登記最多等幾耐，之後有乜推乜
HISTORY_HOURS = 6             # 最早嘅 pass 早過咁多就當「以前見過」
LEARNING_DAYS = 14            # DB 歷史未夠咁多日就唔 push
MAX_PER_RUN = 3               # 一輪最多推幾個
RETRY_MINUTES = 5             # 送唔到隔幾耐再試
GIVE_UP_MINUTES = 60          # 數返幾耐內嘅失敗次數
MAX_ATTEMPTS = 3              # 失敗幾多次就放棄

JST = timezone(timedelta(hours=9))


@dataclass
class Seen:
    """一架機喺近 LOOKBACK_SECONDS 嘅 raw 入面嘅樣。"""
    rows: int = 0
    first: datetime | None = None
    last: datetime | None = None
    flight: str | None = None                                  # 最近一行有嘅 callsign
    categories: Counter = field(default_factory=Counter)
    designators: Counter = field(default_factory=Counter)      # 航空公司代號 → 幾多行

    @property
    def category(self):
        return self.categories.most_common(1)[0][0] if self.categories else None


def clean(value):
    """registry 嘅值：None、空白同 '-' 都當冇。"""
    value = (value or '').strip()
    return '' if value == '-' else value


def parse_ts(value):
    """ISO 字串 → aware datetime；壞值回 None。冇時區當 UTC。"""
    try:
        dt = datetime.fromisoformat(value)
    except (TypeError, ValueError):
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def summarise(rows):
    """raw row `(icao, flight, category, seen_at)` → `{icao: Seen}`。次序唔拘。"""
    seen = {}
    for icao, flight, category, seen_at in rows:
        when = parse_ts(seen_at)
        if when is None or not icao:
            continue
        s = seen.setdefault(icao, Seen())
        s.rows += 1
        flight = (flight or '').strip()
        if s.first is None or when < s.first:
            s.first = when
        if s.last is None or when >= s.last:
            s.last = when
            s.flight = flight or s.flight
        elif flight and not s.flight:
            s.flight = flight
        if category:
            s.categories[category] += 1
        code = vrs_lookup.designator(flight)
        if code:
            s.designators[code] += 1
    return seen


def history_cutoff_day(now):
    """JST 日期字串：最早嘅 pass_date 細過佢就當「以前見過」。"""
    return (now - timedelta(hours=HISTORY_HOURS)).astimezone(JST).strftime('%Y-%m-%d')


def day_start(day):
    """JST 日期字串 → 嗰日 00:00 JST（補 history 行嘅 seen_at 用，準到日就夠）。"""
    return datetime.strptime(day, '%Y-%m-%d').replace(tzinfo=JST)


def same_company(a, b):
    """兩個公司名係咪同一間（唔理大細楷同標點；一個包住另一個都當係）。"""
    a = ''.join(ch for ch in a.lower() if ch.isalnum())
    b = ''.join(ch for ch in b.lower() if ch.isalnum())
    if not a or not b:
        return False
    return a == b or (min(len(a), len(b)) >= 4 and (a in b or b in a))


def message(kinds, icao, flight, registration=None, aircraft_type=None, operator=None, country=None,
            route=None):
    """例：「★ 第一次見（新機型、新註冊號）· VAJ95A | T7-TBA | GL7T | Avcon Jet San Marino | 聖馬力諾」。

    冇 callsign 用 hex（大楷）認機；有登記就同 push rule 一樣附 FR24 link。
    """
    what = '、'.join(text for kind, text in KIND_TEXT.items() if kind in kinds)
    hex_label = icao.upper()
    parts = [(flight or '').strip() or hex_label]
    if not registration:
        if parts[0] != hex_label:
            parts.append(hex_label)
    elif registration.replace('-', '').upper() != parts[0].replace('-', '').upper():
        parts.append(registration)      # 私人機成日用登記號碼做 callsign：唔好寫兩次
    parts += [p for p in (aircraft_type, operator, country if country != '未知' else None, route) if p]
    msg = f'★ 第一次見（{what}）· ' + ' | '.join(parts)
    if registration:
        msg += f'\nhttps://www.flightradar24.com/data/aircraft/{registration.lower()}'
    return msg


# ---- DB ------------------------------------------------------------------

def recent_rows(now):
    """近 LOOKBACK_SECONDS 嘅 raw（界線帶 6 位微秒先可以同 seen_at 字串比）。"""
    cutoff = (now - timedelta(seconds=LOOKBACK_SECONDS)).isoformat(timespec='microseconds')
    with connection.cursor() as cur:
        cur.execute('SELECT icao, flight, category, seen_at FROM sightings_raw WHERE seen_at >= %s', [cutoff])
        return cur.fetchall()


def known_values(kind, values):
    values = list(values)
    if not values:
        return set()
    return set(FirstSeen.objects.filter(kind=kind, value__in=values).values_list('value', flat=True))


def registry_rows(icaos):
    """`{icao: {'registration', 'aircraft_type', 'operator', 'country'}}`（值已經 clean）。"""
    icaos = list(icaos)
    if not icaos:
        return {}
    with connection.cursor() as cur:
        cur.execute(
            'SELECT icao, registration, aircraft_type, operator, country FROM aircraft_registry_cache '
            'WHERE icao IN (' + ', '.join(['%s'] * len(icaos)) + ')', icaos)
        return {r[0]: {'registration': clean(r[1]), 'aircraft_type': clean(r[2]).upper(),
                       'operator': clean(r[3]), 'country': clean(r[4])} for r in cur.fetchall()}


def first_pass_days(icaos):
    """`{icao: 最早嘅 pass_date}`（idx_passes_icao_date，唔使掂 row）。"""
    icaos = list(icaos)
    if not icaos:
        return {}
    with connection.cursor() as cur:
        cur.execute(
            'SELECT icao, MIN(pass_date) FROM aircraft_passes '
            'WHERE icao IN (' + ', '.join(['%s'] * len(icaos)) + ') GROUP BY icao', icaos)
        return dict(cur.fetchall())


def earlier_type_owner(aircraft_type, icao, cutoff_day):
    """有冇第二架同機型嘅機喺 cutoff_day 之前見過；有就回 `(icao, pass_date)`（最早嗰架）。

    機型可以係事後先補到（表入面未有嗰款，但其實一早見過）。
    """
    with connection.cursor() as cur:
        cur.execute('SELECT icao FROM aircraft_registry_cache WHERE aircraft_type = %s AND icao <> %s',
                    [aircraft_type, icao])
        others = [r[0] for r in cur.fetchall()]
    earlier = [(day, other) for other, day in first_pass_days(others).items() if day and day < cutoff_day]
    if not earlier:
        return None
    day, other = min(earlier)
    return other, day


def designator_first_day(code):
    """呢個代號最早嘅 pass_date（flight 冇 index，要掃成張表：只喺見到新代號嗰陣先行）。"""
    with connection.cursor() as cur:
        cur.execute('SELECT MIN(pass_date) FROM aircraft_passes WHERE flight LIKE %s', [code + '%'])
        return cur.fetchone()[0]


def operator_entries(codes):
    """`{代號: (公司名, source)}`（callsign_operators）。"""
    codes = list(codes)
    if not codes:
        return {}
    with connection.cursor() as cur:
        cur.execute('SELECT designator, name, source FROM callsign_operators '
                    'WHERE designator IN (' + ', '.join(['%s'] * len(codes)) + ')', codes)
        return {r[0]: (r[1], r[2]) for r in cur.fetchall()}


def in_learning_period(now):
    with connection.cursor() as cur:
        cur.execute('SELECT MIN(pass_date) FROM aircraft_passes')
        first_day = cur.fetchone()[0]
    return not first_day or (now.astimezone(JST).date() - day_start(first_day).date()).days < LEARNING_DAYS


def recent_failures(icao, now):
    """呢架機近 GIVE_UP_MINUTES 內送唔到嘅時間（push_log）。"""
    since = (now - timedelta(minutes=GIVE_UP_MINUTES)).isoformat()
    with connection.cursor() as cur:
        cur.execute('SELECT pushed_at FROM push_log WHERE label = %s AND icao = %s AND ok = 0 AND pushed_at >= %s',
                    [LABEL, icao, since])
        return [t for t in (parse_ts(r[0]) for r in cur.fetchall()) if t]


def log_push(now, icao, flight, registration, route, http_status, ok):
    with connection.cursor() as cur:
        cur.execute(
            'INSERT INTO push_log (pushed_at, icao, callsign, registration, label, route, http_status, ok) '
            'VALUES (%s, %s, %s, %s, %s, %s, %s, %s)',
            [now.isoformat(), icao, flight, registration or None, LABEL, route, http_status, 1 if ok else 0])


def record(kind, value, icao, flight, seen_at, status):
    """記低一個「第一次」；已經有就唔郁（回 False）。"""
    _, created = FirstSeen.objects.get_or_create(
        kind=kind, value=value,
        defaults={'icao': icao, 'flight': flight or None, 'seen_at': seen_at, 'status': status})
    return created


# ---- 每輪 -----------------------------------------------------------------

def run(now, toggles, send):
    """做一輪。回 `[(icao, [kind, ...], 結果)]` 畀 command 印。

    `toggles` = {kind: 開唔開 push}；`send(msg)` 回 HTTP status，冇 push secret 就傳 None（照記錄，唔 push）。
    """
    seen = {icao: s for icao, s in summarise(recent_rows(now)).items()
            if s.rows >= MIN_ROWS and not icao.startswith('~')}
    if not seen:
        return []
    known_airframes = known_values(AIRFRAME, seen)
    new_icaos = [icao for icao in sorted(seen) if icao not in known_airframes]
    carriers = {}       # 代號 → 帶嚟嗰架機
    for icao in sorted(seen):
        for code, n in seen[icao].designators.items():
            if n >= MIN_ROWS:
                carriers.setdefault(code, icao)
    known_airlines = known_values(AIRLINE, carriers)
    new_codes = [code for code in sorted(carriers) if code not in known_airlines]
    if not new_icaos and not new_codes:
        return []           # 平時到呢度就完

    cutoff_day = history_cutoff_day(now)
    registry = registry_rows(set(new_icaos) | {carriers[code] for code in new_codes})
    first_days = first_pass_days(new_icaos)
    events = {}         # icao → [(kind, value)]
    waiting = set()     # 新機身，登記未到
    names = {}          # icao → 新航空公司個名（registry 未必有）

    for icao in new_icaos:
        s = seen[icao]
        info = registry.get(icao) or {}
        day = first_days.get(icao)
        if day and day < cutoff_day:
            record(AIRFRAME, icao, icao, s.flight, day_start(day), FirstSeen.HISTORY)
            continue
        if category_group(s.category) in ('ground', 'obstacle'):
            continue
        settled = (now - s.first).total_seconds() >= SETTLE_SECONDS
        if not info.get('registration'):
            waiting.add(icao)
            continue
        if not settled and not any(n >= MIN_ROWS for n in s.designators.values()):
            continue        # 等埋 callsign
        events.setdefault(icao, []).append((AIRFRAME, icao))
        aircraft_type = info.get('aircraft_type')
        if aircraft_type and not known_values(TYPE, [aircraft_type]):
            owner = earlier_type_owner(aircraft_type, icao, cutoff_day)
            if owner:
                record(TYPE, aircraft_type, owner[0], None, day_start(owner[1]), FirstSeen.HISTORY)
            else:
                events[icao].append((TYPE, aircraft_type))

    operators = operator_entries(new_codes)
    for code in new_codes:
        icao = carriers[code]
        s = seen[icao]
        entry = operators.get(code)
        if not entry:
            continue        # 唔係航空公司代號（登記號碼式 callsign、亂碼）
        name, source = entry
        if source == 'history':
            # 歷史夠多先會係 history：老主顧，只係表入面冇
            record(AIRLINE, code, icao, s.flight, s.first, FirstSeen.HISTORY)
            continue
        operator = (registry.get(icao) or {}).get('operator')
        if operator and not same_company(operator, name):
            continue        # 架機係第二間公司嘅：callsign 打錯
        if icao in waiting and (now - s.first).total_seconds() < SETTLE_SECONDS:
            continue        # 等埋登記一齊推
        day = designator_first_day(code)
        if day and day < cutoff_day:
            record(AIRLINE, code, icao, s.flight, day_start(day), FirstSeen.HISTORY)
            continue
        events.setdefault(icao, []).append((AIRLINE, code))
        names[icao] = name

    if not events:
        return []
    learning = in_learning_period(now)
    results = []
    claimed = set()     # 同一輪兩架機帶嚟同一樣新嘢：先到先得
    pushes = 0
    for icao in sorted(events):
        found = [e for e in events[icao] if e not in claimed]
        if not found:
            continue
        s = seen[icao]
        kinds = [kind for kind, _ in found]
        if learning or send is None or not any(toggles.get(kind) for kind in kinds):
            status = FirstSeen.HISTORY if learning else FirstSeen.SKIPPED
            for kind, value in found:
                record(kind, value, icao, s.flight, s.first, status)
            claimed.update(found)
            results.append((icao, kinds, status))
            continue
        if pushes >= MAX_PER_RUN:
            continue        # 下一輪
        failures = recent_failures(icao, now)
        if failures and now - max(failures) < timedelta(minutes=RETRY_MINUTES):
            continue
        claimed.update(found)
        info = registry.get(icao) or {}
        route = callsign_route(s.flight)
        http_status = send(message(kinds, icao, s.flight, info.get('registration'), info.get('aircraft_type'),
                                   info.get('operator') or names.get(icao), info.get('country'), route))
        pushes += 1
        ok = bool(http_status and 200 <= http_status < 300)
        log_push(now, icao, s.flight, info.get('registration'), route, http_status, ok)
        if ok:
            for kind, value in found:
                record(kind, value, icao, s.flight, s.first,
                       FirstSeen.PUSHED if toggles.get(kind) else FirstSeen.SKIPPED)
        elif len(failures) + 1 >= MAX_ATTEMPTS:
            for kind, value in found:
                record(kind, value, icao, s.flight, s.first, FirstSeen.FAILED)
        results.append((icao, kinds, f'status={http_status}'))
    return results


# ---- 舊資料（seed_first_seen）---------------------------------------------

def earliest_by_type(first, types):
    """`first` = {icao: (第一次見, callsign)}；`types` = [(icao, 機型)] → {機型: (icao, 第一次見, callsign)}。"""
    out = {}
    for icao, aircraft_type in types:
        aircraft_type = clean(aircraft_type).upper()
        if not aircraft_type or icao not in first:
            continue
        when, flight = first[icao]
        if aircraft_type not in out or when < out[aircraft_type][1]:
            out[aircraft_type] = (icao, when, flight)
    return out


def history_rows():
    """由 aircraft_passes 同 registry 計返全部「第一次」。回 `[(kind, value, icao, callsign, 時間)]`。

    時間欄係字串、UTC 同 JST 兩種寫法都有，所以先用 pass_date 揀出第一日，再喺 Python 比時間。
    """
    rows = []
    with connection.cursor() as cur:
        cur.execute(
            'SELECT p.icao, p.flight, p.first_seen FROM aircraft_passes p '
            'JOIN (SELECT icao, MIN(pass_date) AS d FROM aircraft_passes GROUP BY icao) m '
            'ON m.icao = p.icao AND m.d = p.pass_date')
        first = {}
        for icao, flight, first_seen in cur.fetchall():
            when = parse_ts(first_seen)
            if when is None or icao.startswith('~'):
                continue
            if icao not in first or when < first[icao][0]:
                first[icao] = (when, (flight or '').strip() or None)
        rows += [(AIRFRAME, icao, icao, flight, when) for icao, (when, flight) in first.items()]

        cur.execute('SELECT icao, aircraft_type FROM aircraft_registry_cache')
        rows += [(TYPE, aircraft_type, icao, flight, when)
                 for aircraft_type, (icao, when, flight) in earliest_by_type(first, cur.fetchall()).items()]

        # 航空公司代號：先搵每個代號第一日有邊啲 callsign，再逐日攞嗰啲 pass
        cur.execute('SELECT designator FROM callsign_operators')
        airline_codes = {r[0] for r in cur.fetchall()}
        cur.execute("SELECT flight, MIN(pass_date) FROM aircraft_passes "
                    "WHERE flight IS NOT NULL AND flight <> '' GROUP BY flight")
        first_day = {}      # 代號 → 第一日
        flights_on = {}     # (代號, 日) → callsign
        for flight, day in cur.fetchall():
            code = vrs_lookup.designator(flight)
            if code not in airline_codes:
                continue
            flights_on.setdefault((code, day), []).append(flight)
            if code not in first_day or day < first_day[code]:
                first_day[code] = day
        by_day = {}
        for code, day in first_day.items():
            by_day.setdefault(day, []).extend(flights_on[(code, day)])
        best = {}           # 代號 → (時間, icao, callsign)
        for day, flights in by_day.items():
            cur.execute(
                'SELECT icao, flight, first_seen FROM aircraft_passes WHERE pass_date = %s '
                'AND flight IN (' + ', '.join(['%s'] * len(flights)) + ')', [day, *flights])
            for icao, flight, first_seen in cur.fetchall():
                code, when = vrs_lookup.designator(flight), parse_ts(first_seen)
                if when is None or first_day.get(code) != day:
                    continue
                if code not in best or when < best[code][0]:
                    best[code] = (when, icao, flight.strip())
        rows += [(AIRLINE, code, icao, flight, when) for code, (when, icao, flight) in best.items()]
    return rows
