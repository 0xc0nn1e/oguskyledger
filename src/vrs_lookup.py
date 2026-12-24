"""VRS standing-data 嘅機身同航空公司資料（純 stdlib、冇 DB；enrich_* script 同 Django 共用）。

資料：https://github.com/vradarserver/standing-data（CC0）。clone 喺 data/vrs-standing-data，
`manage.py import_vrs_routes` / daily_maintenance 每日用 git 更新（淨係 bulk 下載，唔送任何嘢出去）。

- `aircraft/schema-01/7/78/789.csv`：ICAO,Registration,ModelICAO,…,IsPrivateOperator,Operator,AirlineCode,…
  只有 VRS 用戶 2022-06 之後提交過嘅機（大約係我哋見過嘅機四分一），但入面有接收機資料庫冇嘅新機。
- `airlines/schema-01/airlines.csv`：Code,Name,ICAO,IATA,…

航空公司名點揀（FR24 2026-05 之後查唔到，呢度代替佢）：
1. callsign 頭三個字母（ICAO 代號）喺我哋自己歷史入面夠一致（見 `build_operator_table`）→ 用返一向嘅寫法，
   統計先唔會將同一間公司分做兩行（例如 FR24 叫 Starflyer，VRS 叫 Star Flyer）。
2. 冇歷史就用 VRS airlines 個名，但要有旁證：嗰個 callsign 喺 VRS 有航線，或者 VRS 機身資料
   寫明係嗰間公司。軍機同公務機嘅 callsign 成日撞正冷門代號（JFS 係航空自衛隊加油機，
   VRS airlines 入面 JFS 係印尼一間飛行學校），冇旁證就寧願留空。
3. 都冇就用 VRS 機身資料嘅 Operator。
"""

import csv
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
CLONE_DIR = ROOT / 'data' / 'vrs-standing-data'

# 歷史要幾強先信：嗰個代號至少咁多個 pass，而且最多嗰個名佔咁多成
HISTORY_MIN_PASSES = 50
HISTORY_MIN_SHARE = 0.8

# VRS 用呢啲字代表「登記唔定／唔知」（例如美國海軍 P-8 全部寫 VARIOUS），唔係真登記
PLACEHOLDER_REGISTRATIONS = {'VARIOUS', 'UNKNOWN'}

_HEX_RE = re.compile(r'^[0-9A-F]{6}$')
_DESIGNATOR_RE = re.compile(r'^([A-Z]{3})[0-9]')


def designator(callsign):
    """`CCA123` → `CCA`；唔似航班 callsign（登記號碼、空白）回 None。"""
    if not isinstance(callsign, str):
        return None
    m = _DESIGNATOR_RE.match(callsign.strip().upper())
    return m.group(1) if m else None


def aircraft_row(root, icao):
    """ICAO hex → `{registration, model, operator, airline_code}`；VRS 冇嗰架機（或者未有 clone）回 None。

    一架機一個細 CSV（按 hex 頭三位分檔），所以逐架查都好快。
    """
    code = (icao or '').strip().upper()
    if not _HEX_RE.match(code):
        return None
    path = Path(root, 'aircraft', 'schema-01', code[0], code[:2], code[:3] + '.csv')
    try:
        with path.open(encoding='utf-8-sig', newline='') as f:
            for r in csv.DictReader(f):
                if (r.get('ICAO') or '').strip().upper() != code:
                    continue
                registration = (r.get('Registration') or '').strip()
                if registration.upper() in PLACEHOLDER_REGISTRATIONS:
                    registration = ''
                model = (r.get('ModelICAO') or '').strip()
                operator = (r.get('Operator') or '').strip()
                private = (r.get('IsPrivateOperator') or '').strip() == '1' or operator.lower() == 'private'
                return {
                    'registration': registration or None,
                    # 「-GND」呢類係 VRS 自己嘅假機型碼，唔係 ICAO 機型
                    'model': model if model and not model.startswith('-') else None,
                    'operator': operator if operator and not private else None,
                    'airline_code': (r.get('AirlineCode') or '').strip().upper() or None,
                }
    except OSError:
        return None
    return None


def load_airlines(root):
    """ICAO 三字代號 → 航空公司名。未有 clone 回空 dict。"""
    out = {}
    path = Path(root, 'airlines', 'schema-01', 'airlines.csv')
    try:
        with path.open(encoding='utf-8-sig', newline='') as f:
            for r in csv.DictReader(f):
                code = (r.get('ICAO') or '').strip().upper()
                name = (r.get('Name') or '').strip()
                if len(code) == 3 and code.isalpha() and name and code not in out:
                    out[code] = name
    except OSError:
        return {}
    return out


def build_operator_table(history, airlines):
    """砌 `{代號: (名, 來源)}`。

    `history` = {代號: {operator 名: pass 數}}（由 aircraft_passes 數出嚟）；`airlines` = load_airlines()。
    歷史夠強就用歷史最多嗰個名（來源 history），否則用 VRS 個名（來源 vrs，用嘅時候要旁證）。
    """
    table = {}
    for code, counts in history.items():
        total = sum(counts.values())
        if total < HISTORY_MIN_PASSES:
            continue
        name, top = max(counts.items(), key=lambda kv: (kv[1], kv[0]))
        if top / total >= HISTORY_MIN_SHARE:
            table[code] = (name, 'history')
    for code, name in airlines.items():
        table.setdefault(code, (name, 'vrs'))
    return table


def operator_name(table, callsign, has_route, aircraft):
    """揀航空公司名，回 `(名, 來源)`；揀唔到回 `(None, None)`。

    `table` = build_operator_table() 嘅結果；`has_route` = 呢個 callsign 喺 VRS 有冇航線；
    `aircraft` = aircraft_row() 嘅結果或者 None。規則見 module docstring。
    """
    code = designator(callsign)
    entry = table.get(code) if code else None
    if entry and entry[1] == 'history':
        return entry[0], 'callsign'
    airline_code = (aircraft or {}).get('airline_code')
    if entry and (has_route or airline_code == code):
        return entry[0], 'callsign-vrs'
    if aircraft and aircraft.get('operator'):
        known = table.get(airline_code) if airline_code else None
        return (known[0] if known else aircraft['operator']), 'vrs-aircraft'
    return None, None
