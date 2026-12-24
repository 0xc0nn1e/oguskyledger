"""VRS standing-data 航線：callsign → 起訖機場（純 stdlib，build_passes 同 import_vrs_routes 共用）。

資料：https://github.com/vradarserver/standing-data（CC0）
- `routes/schema-01/*/*.csv`：Callsign,Code,Number,AirlineCode,AirportCodes（例如 RJTT-RKSI）
- `airports/schema-01/*/*.csv`：Code,Name,ICAO,IATA,Location,CountryISO2,Latitude,Longitude,AltitudeFeet

規則：
- callsign 照 VRS README 正規化：航空公司碼 + 班次號（去走前導零）。ADS-B 同 VRS 兩邊用同一個 function。
- 合理性：接收機到航線（每段大圓）最短距離超過 MAX_KM 就唔要——收唔到咁遠，多數係
  callsign 撞號或者 VRS 資料過時。多段航線揀最近接收機嗰段做 from/to。
- 顯示格式同 FR24 一樣係「城市 (IATA)」。城市名優先用 FR24 舊資料出現過嘅寫法
  （例如 NGO 叫 Nagoya，VRS 寫 Tokoname），咁 /details 篩選同 /stats 先唔會一個機場分兩行。
"""

import csv
import math
import re
from collections import Counter, defaultdict
from pathlib import Path

MAX_KM = 400
LABEL_MAX = 64          # aircraft_passes.from_airport / to_airport 嘅長度
R_EARTH_KM = 6371.0

_CS_RE = re.compile(r'^([A-Z]{2,3}|[A-Z][0-9]|[0-9][A-Z])(\d[A-Z0-9]*)$')
_NUM_RE = re.compile(r'^(\d{1,4}|\d{1,3}[A-Z]|\d{1,2}[A-Z]{2})$')
_LABEL_RE = re.compile(r'^(.+?)\s*\(([A-Z0-9]{3,4})\)$')


def normalise_callsign(cs):
    """ADS-B／VRS callsign → `JAL123` 式 key；認唔到（例如登記號碼）回 None。"""
    if not isinstance(cs, str):
        return None
    m = _CS_RE.match(cs.strip().upper())
    if not m:
        return None
    code, num = m.groups()
    num = num.lstrip('0')
    if not num or num.isalpha():
        num = '0' + num
    return code + num if _NUM_RE.match(num) else None


def _csv_rows(root, kind):
    for path in sorted(Path(root, kind, 'schema-01').glob('*/*.csv')):
        with path.open(encoding='utf-8-sig', newline='') as f:
            yield from csv.DictReader(f)


def load_airports(root):
    """ICAO 碼 → {iata, location, name, lat, lon}；冇座標嘅唔要。"""
    out = {}
    for r in _csv_rows(root, 'airports'):
        code = (r.get('Code') or '').strip()
        try:
            lat, lon = float(r['Latitude']), float(r['Longitude'])
        except (KeyError, TypeError, ValueError):
            continue
        if code and code not in out:
            out[code] = {'iata': (r.get('IATA') or '').strip(),
                         'location': (r.get('Location') or '').strip(),
                         'name': (r.get('Name') or '').strip(),
                         'lat': lat, 'lon': lon}
    return out


def load_routes(root, only=None):
    """正規化 callsign → 機場碼 list。同一個 callsign 出現多次就用第一個。

    畀咗 `only`（正規化 callsign 嘅 set）就淨係留呢啲：成份資料有六十幾萬條，
    淨係查幾百個嗰陣唔使全部擺入記憶體（forecast job 估目的地用）。
    """
    out = {}
    for r in _csv_rows(root, 'routes'):
        cs = normalise_callsign(r.get('Callsign'))
        if only is not None and cs not in only:
            continue
        codes = [c for c in (r.get('AirportCodes') or '').strip().split('-') if c]
        if cs and len(codes) >= 2 and cs not in out:
            out[cs] = codes
    return out


def _arc(p1, l1, p2, l2):
    h = math.sin((p2 - p1) / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin((l2 - l1) / 2) ** 2
    return 2 * math.asin(math.sqrt(min(1.0, h)))


def _bearing(p1, l1, p2, l2):
    return math.atan2(math.sin(l2 - l1) * math.cos(p2),
                      math.cos(p1) * math.sin(p2) - math.sin(p1) * math.cos(p2) * math.cos(l2 - l1))


def leg_distance_km(a, b, rx):
    """接收機 rx 到 a→b 大圓航段嘅最短距離（km）。三個都係 (lat, lon)。"""
    la1, lo1, la2, lo2 = map(math.radians, (*a, *b))
    lat0, lon0 = map(math.radians, rx)
    d13 = _arc(la1, lo1, lat0, lon0)
    d12 = _arc(la1, lo1, la2, lo2)
    dtheta = _bearing(la1, lo1, lat0, lon0) - _bearing(la1, lo1, la2, lo2)
    xt = math.asin(math.sin(d13) * math.sin(dtheta))
    along = math.acos(max(-1.0, min(1.0, math.cos(d13) / max(math.cos(xt), 1e-12))))
    if math.cos(dtheta) < 0 or along > d12:   # 最近點喺航段外：用兩端
        d = min(d13, _arc(la2, lo2, lat0, lon0))
    else:
        d = abs(xt)
    return d * R_EARTH_KM


def nearest_leg(codes, airports, rx):
    """航線入面最近接收機嗰段：回 (from_code, to_code, km)；冇一段計到就回 None。"""
    best = None
    for a, b in zip(codes, codes[1:]):
        if a not in airports or b not in airports:
            continue
        pa, pb = airports[a], airports[b]
        km = leg_distance_km((pa['lat'], pa['lon']), (pb['lat'], pb['lon']), rx)
        if best is None or km < best[2]:
            best = (a, b, km)
    return best


def city_names(labels):
    """FR24 嘅「城市 (IATA)」→ {IATA: 最常見城市名}。labels 係 {label: 次數}。"""
    votes = defaultdict(Counter)
    for label, n in labels.items():
        m = _LABEL_RE.match((label or '').strip())
        if m:
            votes[m.group(2)][m.group(1)] += n
    return {code: c.most_common(1)[0][0] for code, c in votes.items()}


def airport_label(code, airports, names):
    """ICAO 碼 → 「城市 (IATA)」。冇 IATA 就括住 ICAO 碼，冇城市名就用機場名。"""
    ap = airports.get(code) or {}
    iata = ap.get('iata') or ''
    key = iata if len(iata) == 3 else code
    city = names.get(key) or ap.get('location') or ap.get('name') or key
    city = city[:LABEL_MAX - len(key) - 3].rstrip()
    return f'{city} ({key})'


def build_routes(routes, airports, rx, names, max_km=MAX_KM):
    """{callsign: 機場碼 list} → 接收機 max_km 內嘅航線（dict list，按 callsign 排）。"""
    out = []
    legs = {}
    for cs, codes in sorted(routes.items()):
        key = '-'.join(codes)
        if key not in legs:
            legs[key] = nearest_leg(codes, airports, rx)
        leg = legs[key]
        if leg is None or leg[2] > max_km:
            continue
        out.append({'callsign': cs, 'airport_codes': key[:128],
                    'from_airport': airport_label(leg[0], airports, names),
                    'to_airport': airport_label(leg[1], airports, names),
                    'distance_km': round(leg[2], 1)})
    return out
